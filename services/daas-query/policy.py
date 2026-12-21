# -*- coding: utf-8 -*-
"""
daas-query 治理策略与脱敏引擎 (v2.3.0)
纯 Python 实现（零新增第三方依赖），提供：
- 受众规则预设加载与环境变量热覆盖 (tech / executive / branch / hr)
- UserContext 用户上下文预留解析钩子（5 分钟 TTL 缓存 + 优雅降级）
- 数据源白名单、表名黑白名单、SQL 静态表名提取与防死循环拒绝响应
- 血缘/目录受限表提前标注（保留完整源码与血缘节点）
- 内存双自动脱敏（列名关键词 + 内容正则兜底）
- 探查类 SQL 启发式识别与呈现规范注入
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

import httpx

logger = logging.getLogger("daas-query.policy")

RULES_DIR = Path(__file__).resolve().parent / "rules"
_AUDIENCE_MODE_RE = re.compile(r"^[a-z0-9_-]{1,32}$")


def discover_audience_modes(rules_dir: Path | None = None) -> tuple[str, ...]:
    """动态扫描目标目录下所有 *.json 文件名（去后缀并转小写），发现可用受众模式。"""
    target_dir = rules_dir or RULES_DIR
    if not target_dir.is_dir():
        return ("tech",)
    modes = sorted(
        path.stem.strip().lower()
        for path in target_dir.glob("*.json")
        if path.is_file() and _AUDIENCE_MODE_RE.fullmatch(path.stem.strip().lower())
    )
    return tuple(modes) if modes else ("tech",)


VALID_AUDIENCE_MODES = discover_audience_modes()
_USER_CONTEXT_TTL_SECONDS = 300.0

DEFAULT_SENSITIVE_COLUMNS: tuple[str, ...] = (
    "cust_name",
    "customername",
    "khxm",
    "khmc",
    "real_name",
    "acct_name",
    "acctname",
    "id_no",
    "id_card",
    "sfzh",
    "cert_no",
    "mobile",
    "phone",
    "tel",
    "acct_no",
    "card_no",
    "bank_card",
    "salary",
    "wage",
    "bonus",
)

_AMOUNT_OR_NUMERIC_SENSITIVE_HINTS = ("salary", "wage", "bonus")

_NAME_LIKE_COLUMN_HINTS: tuple[str, ...] = (
    "cust_name",
    "customername",
    "khxm",
    "khmc",
    "real_name",
    "acct_name",
    "acctname",
)

_NON_NAME_COLUMN_EXCLUSIONS: tuple[str, ...] = (
    "id",
    "cert",
    "sfzh",
    "card",
    "acct_no",
    "mobile",
    "phone",
    "tel",
    "salary",
    "wage",
    "bonus",
)

_CORP_ENTITY_HINTS: tuple[str, ...] = (
    "公司", "有限", "银行", "农商", "信用社", "政府", "局", "委", "办", "院", "校", "所", "站",
    "厂", "店", "行", "中心", "集团", "实业", "担保", "贸易", "科技", "置业", "开发", "合作社",
    "协会", "基金会", "事务所", "合伙", "投资", "控股", "物业", "工程", "建筑", "医院", "卫生",
    "学校", "中学", "小学", "幼儿园", "村委", "社区", "财政", "税务",
)

_TRAILING_PARENS_RE = re.compile(r"\s*[（(][^()（）]*[)）]\s*$")
_CHINESE_PERSON_NAME_RE = re.compile(r"[\u4e00-\u9fff]{2,4}")
_CHINESE_MINORITY_NAME_RE = re.compile(r"[\u4e00-\u9fff]{1,8}(?:·[\u4e00-\u9fff]{1,8})+")

# 正则兜底：18 位身份证号、16~19 位银行卡号、11 位手机号
_ID_CARD_RE = re.compile(
    r"(?<!\d)([1-9]\d{5}(?:18|19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx])(?!\d)"
)
_BANK_CARD_RE = re.compile(r"(?<![\d.-])(\d{16,19})(?![\d.])")
_MOBILE_RE = re.compile(r"(?<![\d.-])(1[3-9]\d{9})(?![\d.])")

_SQL_TOKEN_RE = re.compile(
    r"--[^\r\n]*"
    r"|/\*[\s\S]*?\*/"
    r"|'(?:''|\\.|[^'\\])*'"
    r'|"(?:""|\\.|[^"\\])*"'
    r"|`(?:``|[^`])*`"
    r"|[A-Za-z_][A-Za-z0-9_$#]*"
    r"|\d+"
    r"|\."
    r"|\S",
    re.MULTILINE,
)

_EXPLORE_LIMIT_RE = re.compile(r"\bLIMIT\s+(\d+)\b", re.IGNORECASE)
_EXPLORE_FETCH_RE = re.compile(r"\bFETCH\s+FIRST\s+(\d+)\s+ROWS?\s+ONLY\b", re.IGNORECASE)
_GROUP_BY_RE = re.compile(r"\bGROUP\s+BY\b", re.IGNORECASE)
_SELECT_DISTINCT_RE = re.compile(r"\bSELECT\s+DISTINCT\b", re.IGNORECASE)
_SELECT_AGG_PROBE_RE = re.compile(r"\bSELECT\s+(?:MAX|MIN)\s*\(", re.IGNORECASE)


@dataclass(frozen=True)
class UserContext:
    """用户上下文预留钩子（供后续行级数据域/分支机构权限扩展）。"""

    user_id: str
    name: str = ""
    org_code: str = ""
    org_name: str = ""
    dept_name: str = ""
    role: str = ""
    dept_code: str = ""
    seclevel: str = ""
    is_active: bool = True


_USER_CONTEXT_CACHE: dict[tuple[str, str], tuple[float, UserContext]] = {}


def clear_user_context_cache() -> None:
    """清空用户上下文内存缓存（主要供单元测试使用）。"""
    _USER_CONTEXT_CACHE.clear()


async def resolve_user_context(
    user_id: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> UserContext:
    """
    根据 user_id 解析用户机构/部门上下文。
    - 未配置 DAAS_USER_CONTEXT_URL 时直接返回仅含 user_id 的默认对象。
    - 配置时启用 5 分钟内存 TTL 缓存，禁用代理 (trust_env=False)，异常时优雅降级。
    """
    clean_uid = (user_id or "").strip() or "unknown"
    url = os.getenv("DAAS_USER_CONTEXT_URL", "").strip()
    if not url:
        return UserContext(user_id=clean_uid)

    cache_key = (url, clean_uid)
    now = time.monotonic()
    cached = _USER_CONTEXT_CACHE.get(cache_key)
    if cached is not None and cached[0] > now:
        return cached[1]

    client_kwargs: dict[str, Any] = {
        "timeout": httpx.Timeout(5.0),
        "trust_env": False,
    }
    if transport is not None:
        client_kwargs["transport"] = transport

    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.get(
                url,
                params={"user_id": clean_uid},
                headers={"Accept": "application/json", "X-Hub-User-Id": clean_uid},
            )
        if resp.status_code >= 400:
            logger.warning("resolve_user_context failed status=%s user_id=%s", resp.status_code, clean_uid)
            return UserContext(user_id=clean_uid)
        payload = resp.json()
        if not isinstance(payload, dict):
            return UserContext(user_id=clean_uid)
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        ctx_obj = UserContext(
            user_id=str(data.get("user_id") or clean_uid).strip() or clean_uid,
            name=str(data.get("name") or "").strip(),
            org_code=str(data.get("org_code") or "").strip(),
            org_name=str(data.get("org_name") or "").strip(),
            dept_name=str(data.get("dept_name") or "").strip(),
            role=str(data.get("role") or "").strip(),
        )
        _USER_CONTEXT_CACHE[cache_key] = (now + _USER_CONTEXT_TTL_SECONDS, ctx_obj)
        return ctx_obj
    except Exception as exc:
        logger.warning("resolve_user_context degraded user_id=%s error=%s", clean_uid, exc.__class__.__name__)
        return UserContext(user_id=clean_uid)


@dataclass(frozen=True)
class DaasPolicy:
    """运行期合并后的 DAAS 治理策略。"""

    audience_mode: str = "tech"
    mask_enabled: bool = True
    max_rows_cap: int = 300
    allowed_datasources: tuple[str, ...] = ()
    deny_table_patterns: tuple[str, ...] = ()
    allow_table_patterns: tuple[str, ...] = ()
    mask_extra_columns: tuple[str, ...] = ()
    mask_exclude_columns: tuple[str, ...] = ()
    presentation_rule: str = ""
    row_scope_policy: dict[str, Any] = field(default_factory=lambda: {"enabled": False, "org_column": ""})

    @property
    def effective_mask_columns(self) -> tuple[str, ...]:
        excluded = {col.strip().lower() for col in self.mask_exclude_columns if col.strip()}
        base = [col for col in DEFAULT_SENSITIVE_COLUMNS if col.lower() not in excluded]
        return _dedupe_preserve_order(
            base + [col.lower() for col in self.mask_extra_columns]
        )


def _dedupe_preserve_order(items: list[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        clean = str(item).strip()
        if clean and clean not in seen:
            seen.add(clean)
            result.append(clean)
    return tuple(result)


def _split_csv_env(env_name: str) -> list[str]:
    raw = os.getenv(env_name, "")
    if not raw or not raw.strip():
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


def _parse_bool_str(raw: str | None, default: bool) -> bool:
    if raw is None or not str(raw).strip():
        return default
    val = str(raw).strip().lower()
    if val in {"1", "true", "yes", "on"}:
        return True
    if val in {"0", "false", "no", "off"}:
        return False
    return default


def _parse_clamped_int(raw: str | None, default: int, minimum: int = 1, maximum: int = 500) -> int:
    if raw is None or not str(raw).strip():
        return max(minimum, min(maximum, default))
    try:
        parsed = int(str(raw).strip())
    except ValueError:
        return max(minimum, min(maximum, default))
    return max(minimum, min(maximum, parsed))


def _load_preset_json(mode: str, rules_dir: Path) -> dict[str, Any]:
    path = rules_dir / f"{mode}.json"
    if not path.is_file():
        logger.warning("Preset rule file missing: %s, falling back to tech defaults", path)
        return {
            "audience_mode": "tech",
            "mask_enabled": True,
            "max_rows_cap": 300,
            "deny_table_patterns": [],
            "presentation_rule": "",
            "row_scope_policy": {"enabled": False, "org_column": ""},
        }
    return json.loads(path.read_text(encoding="utf-8"))


def load_policy(rules_dir: Path | None = None) -> DaasPolicy:
    """按 DAAS_AUDIENCE_MODE 加载预设 JSON，并叠加环境变量覆盖。"""
    target_dir = rules_dir or RULES_DIR
    raw_mode = os.getenv("DAAS_AUDIENCE_MODE", "tech").strip().lower()
    if not _AUDIENCE_MODE_RE.fullmatch(raw_mode) or not (target_dir / f"{raw_mode}.json").is_file():
        logger.warning("Invalid or missing DAAS_AUDIENCE_MODE=%r, falling back to 'tech'", raw_mode)
        raw_mode = "tech"

    preset = _load_preset_json(raw_mode, target_dir)

    preset_mask = bool(preset.get("mask_enabled", True))
    mask_enabled = _parse_bool_str(os.getenv("DAAS_MASK_ENABLED"), preset_mask)

    preset_cap = _parse_clamped_int(str(preset.get("max_rows_cap", 300)), 300, minimum=1, maximum=500)
    max_rows_cap = _parse_clamped_int(os.getenv("DAAS_MAX_ROWS_CAP"), preset_cap, minimum=1, maximum=500)

    allowed_datasources = _dedupe_preserve_order(_split_csv_env("DAAS_ALLOWED_DATASOURCES"))

    preset_deny = [str(p).strip() for p in preset.get("deny_table_patterns", []) if str(p).strip()]
    env_deny = _split_csv_env("DAAS_DENY_TABLE_PATTERNS")
    deny_table_patterns = _dedupe_preserve_order(preset_deny + env_deny)

    preset_allow = [str(p).strip() for p in preset.get("allow_table_patterns", []) if str(p).strip()]
    env_allow = _split_csv_env("DAAS_ALLOW_TABLE_PATTERNS")
    allow_table_patterns = _dedupe_preserve_order(env_allow if env_allow else preset_allow)

    mask_extra_columns = _dedupe_preserve_order([c.lower() for c in _split_csv_env("DAAS_MASK_EXTRA_COLUMNS")])
    preset_mask_exclude = [
        str(c).strip().lower() for c in preset.get("mask_exclude_columns", []) if str(c).strip()
    ]
    mask_exclude_columns = _dedupe_preserve_order(preset_mask_exclude)

    presentation_rule = str(preset.get("presentation_rule") or "").strip()
    row_scope = preset.get("row_scope_policy")
    if not isinstance(row_scope, dict):
        row_scope = {"enabled": False, "org_column": ""}

    return DaasPolicy(
        audience_mode=raw_mode,
        mask_enabled=mask_enabled,
        max_rows_cap=max_rows_cap,
        allowed_datasources=allowed_datasources,
        deny_table_patterns=deny_table_patterns,
        allow_table_patterns=allow_table_patterns,
        mask_extra_columns=mask_extra_columns,
        mask_exclude_columns=mask_exclude_columns,
        presentation_rule=presentation_rule,
        row_scope_policy=dict(row_scope),
    )


def _normalize_table_identifier(table_name: str) -> str:
    cleaned = (table_name or "").strip()
    if not cleaned:
        return ""
    parts = [part.strip().strip("`\"'") for part in cleaned.split(".")]
    parts = [p for p in parts if p]
    return ".".join(parts).lower()


def _table_match_candidates(normalized: str) -> list[str]:
    if not normalized:
        return []
    parts = normalized.split(".")
    candidates = [normalized]
    if len(parts) > 2:
        candidates.append(".".join(parts[-2:]))
    if len(parts) > 1:
        candidates.append(parts[-1])
    return candidates


def _compile_pattern(pattern: str, *, fallback_literal: bool) -> re.Pattern[str] | None:
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error:
        logger.warning("Invalid regex pattern in policy: %r", pattern)
        if fallback_literal:
            return re.compile(re.escape(pattern), re.IGNORECASE)
        return None


def is_datasource_allowed(datasource: str, policy: DaasPolicy) -> bool:
    """检查数据源是否在白名单中（未配置白名单时全部放行）。"""
    clean = (datasource or "").strip().lower()
    if not clean:
        return False
    if not policy.allowed_datasources:
        return True
    allowed = {ds.strip().lower() for ds in policy.allowed_datasources if ds.strip()}
    return clean in allowed


def is_table_allowed(table_name: str, policy: DaasPolicy) -> bool:
    """
    校验表名是否允许访问：
    1. 黑名单正则优先（命中即拒绝）；
    2. 若配置了白名单正则，则至少命中一条白名单。
    """
    normalized = _normalize_table_identifier(table_name)
    if not normalized:
        return False
    candidates = _table_match_candidates(normalized)

    for pat in policy.deny_table_patterns:
        compiled = _compile_pattern(pat, fallback_literal=True)
        if compiled is not None and any(compiled.search(cand) for cand in candidates):
            return False

    if policy.allow_table_patterns:
        for pat in policy.allow_table_patterns:
            compiled = _compile_pattern(pat, fallback_literal=False)
            if compiled is not None and any(compiled.search(cand) for cand in candidates):
                return True
        return False

    return True


def _strip_comments_and_strings(sql: str) -> list[tuple[str, str]]:
    """
    剥离 SQL 注释 (-- / /* */) 与字符串字面量，保留结构化词法 token；
    对双引号文本：仅当处于 FROM / JOIN / . 后的标识符位置且无空白时视为标识符，其余视作字符串字面量剥离。
    """
    tokens: list[tuple[str, str]] = []
    prev_kind = ""
    prev_val = ""

    for match in _SQL_TOKEN_RE.finditer(sql or ""):
        raw = match.group(0)
        if raw.startswith("--") or raw.startswith("/*"):
            continue
        if raw.startswith("'"):
            tokens.append(("STR", ""))
            prev_kind, prev_val = "STR", ""
            continue
        if raw.startswith('"'):
            inner = raw[1:-1].replace('""', '"').strip()
            in_table_pos = (
                (prev_kind == "KW" and prev_val in {"FROM", "JOIN"})
                or prev_kind == "DOT"
                or (prev_kind == "PUNCT" and prev_val == ",")
            )
            if in_table_pos and inner and not any(ch.isspace() for ch in inner):
                tokens.append(("IDENT", inner))
                prev_kind, prev_val = "IDENT", inner
            else:
                tokens.append(("STR", ""))
                prev_kind, prev_val = "STR", ""
            continue
        if raw.startswith("`"):
            inner = raw[1:-1].replace("``", "`").strip()
            if inner:
                tokens.append(("IDENT", inner))
                prev_kind, prev_val = "IDENT", inner
            continue
        if raw == ".":
            tokens.append(("DOT", "."))
            prev_kind, prev_val = "DOT", "."
            continue
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$#]*", raw):
            upper = raw.upper()
            if upper in {"FROM", "JOIN"}:
                tokens.append(("KW", upper))
                prev_kind, prev_val = "KW", upper
            else:
                tokens.append(("IDENT", raw))
                prev_kind, prev_val = "IDENT", raw
            continue
        tokens.append(("PUNCT", raw))
        prev_kind, prev_val = "PUNCT", raw

    return tokens


def _consume_qualified_table(
    tokens: list[tuple[str, str]],
    start_idx: int,
    skip_words: set[str],
) -> tuple[str, int] | None:
    total = len(tokens)
    if start_idx >= total or tokens[start_idx][0] != "IDENT":
        return None
    first = tokens[start_idx][1]
    if first.upper() in skip_words:
        return None
    parts = [first]
    idx = start_idx
    while idx + 2 < total and tokens[idx + 1][0] == "DOT" and tokens[idx + 2][0] == "IDENT":
        parts.append(tokens[idx + 2][1])
        idx += 2
    table_name = ".".join(part.strip("`\"") for part in parts if part.strip("`\""))
    if not table_name:
        return None
    return table_name, idx + 1


def extract_sql_tables(sql: str) -> list[str]:
    """
    先剥离 -- / /* */ 注释与单双引号字符串字面量，
    再不区分大小写提取 FROM（含逗号隐式连接） / JOIN 后的 schema.table 或 table（兼容反引号/双引号）。
    """
    tokens = _strip_comments_and_strings(sql)
    tables: list[str] = []
    seen: set[str] = set()
    skip_words = {"SELECT", "WHERE", "LATERAL", "VALUES", "UNNEST"}
    clause_stop_words = {
        "WHERE",
        "GROUP",
        "ORDER",
        "HAVING",
        "LIMIT",
        "FETCH",
        "UNION",
        "INTERSECT",
        "EXCEPT",
        "JOIN",
        "INNER",
        "LEFT",
        "RIGHT",
        "FULL",
        "CROSS",
        "NATURAL",
        "ON",
        "USING",
        "SET",
        "INTO",
        "VALUES",
        "WINDOW",
        "QUALIFY",
        "FOR",
        "CONNECT",
        "START",
        "PIVOT",
        "UNPIVOT",
    }

    def _record(table_name: str) -> None:
        norm_key = table_name.lower()
        if norm_key not in seen:
            seen.add(norm_key)
            tables.append(table_name)

    i = 0
    total = len(tokens)
    while i < total:
        kind, val = tokens[i]
        if kind == "KW" and val == "FROM":
            pos = i + 1
            while pos < total:
                parsed = _consume_qualified_table(tokens, pos, skip_words)
                if parsed is None:
                    break
                table_name, pos = parsed
                _record(table_name)

                # 跳过可选表别名（如 a 或 AS a）
                if pos < total and tokens[pos][0] == "IDENT" and tokens[pos][1].upper() == "AS":
                    pos += 1
                    if pos < total and tokens[pos][0] in {"IDENT", "STR"}:
                        pos += 1
                elif pos < total and (
                    tokens[pos][0] == "STR"
                    or (tokens[pos][0] == "IDENT" and tokens[pos][1].upper() not in clause_stop_words)
                ):
                    pos += 1

                if pos < total and tokens[pos] == ("PUNCT", ","):
                    pos += 1
                    continue
                break
            i = max(i + 1, pos)
            continue
        if kind == "KW" and val == "JOIN":
            parsed = _consume_qualified_table(tokens, i + 1, skip_words)
            if parsed is not None:
                table_name, next_pos = parsed
                _record(table_name)
                i = next_pos
                continue
        i += 1
    return tables


def build_policy_refusal(blocked_tables: list[str] | tuple[str, ...], reason: str) -> dict[str, Any]:
    """构造策略拦截响应，显式标记不可重试并引导模型避免死循环与幻觉。"""
    tables_list = [str(t) for t in blocked_tables if str(t).strip()]
    target_desc = f"受限对象：{', '.join(tables_list)}" if tables_list else "命中访问控制策略"
    return {
        "ok": False,
        "error_code": "READONLY_VIOLATION",
        "policy_blocked": True,
        "retryable": False,
        "blocked_tables": tables_list,
        "message": (
            f"{reason}（{target_desc}）。"
            "请勿重试该表，优先改查汇总跑批表；若必须依赖受限明细则用业务语言说明当前仅支持汇总统计视图，严禁编造数据。"
        ),
    }


def _collect_candidate_tables_from_payload(payload: dict[str, Any]) -> list[str]:
    candidates: list[str] = []
    procedure_ids: set[str] = set()

    nodes = payload.get("nodes")
    if isinstance(nodes, list):
        for node in nodes:
            if not isinstance(node, dict):
                continue
            ntype = str(node.get("type") or "").strip().lower()
            nid = str(node.get("id") or "").strip()
            nlabel = str(node.get("label") or "").strip()
            if ntype == "procedure":
                if nid:
                    procedure_ids.add(nid.lower())
                if nlabel:
                    procedure_ids.add(nlabel.lower())
            elif ntype == "table" or not ntype:
                if nid:
                    candidates.append(nid)
                elif nlabel:
                    candidates.append(nlabel)

    edges = payload.get("edges")
    if isinstance(edges, list):
        for edge in edges:
            if not isinstance(edge, dict):
                continue
            etype = str(edge.get("edge_type") or "").strip().lower()
            src = str(edge.get("source") or "").strip()
            dst = str(edge.get("target") or "").strip()
            if etype == "read" and src:
                candidates.append(src)
            elif etype == "write" and dst:
                candidates.append(dst)
            else:
                for ref in (src, dst):
                    if ref and ref.lower() not in procedure_ids:
                        candidates.append(ref)

    for key in ("read_tables", "write_tables", "tables", "tables_used"):
        val = payload.get(key)
        if isinstance(val, list):
            for item in val:
                if isinstance(item, str) and item.strip():
                    candidates.append(item.strip())
                elif isinstance(item, dict) and item.get("table_name"):
                    candidates.append(str(item["table_name"]).strip())

    for list_key in ("items", "changes"):
        items = payload.get(list_key)
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                for key in ("read_tables", "write_tables", "tables_used"):
                    sub = item.get(key)
                    if isinstance(sub, list):
                        for tbl in sub:
                            if isinstance(tbl, str) and tbl.strip():
                                candidates.append(tbl.strip())
                if item.get("table_name"):
                    candidates.append(str(item["table_name"]).strip())

    source_code = payload.get("source_code")
    if isinstance(source_code, str) and source_code.strip():
        candidates.extend(extract_sql_tables(source_code))

    target = payload.get("target")
    if isinstance(target, str) and target.strip() and target.strip().lower() not in procedure_ids:
        # 仅当 target 看起来不像存储过程名（或作为 table 节点）时纳入检查
        if not target.strip().upper().startswith("P_"):
            candidates.append(target.strip())

    deduped: list[str] = []
    seen: set[str] = set()
    for cand in candidates:
        norm = _normalize_table_identifier(cand)
        if norm and norm not in procedure_ids and norm not in seen:
            seen.add(norm)
            deduped.append(cand)
    return deduped


def annotate_restricted_tables(
    payload: dict[str, Any],
    policy: DaasPolicy,
    *,
    table_checker: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """
    在不删除、不截断原有存储过程源码与血缘节点的前提下，
    扫描返回体中出现的表名并提前标注命中禁查规则的受限表。
    """
    if not isinstance(payload, dict) or payload.get("ok") is False:
        return payload

    candidates = _collect_candidate_tables_from_payload(payload)
    checker = table_checker or (lambda tbl: is_table_allowed(tbl, policy))
    restricted = [tbl for tbl in candidates if not checker(tbl)]
    if not restricted:
        return payload

    result = dict(payload)
    result["restricted_tables"] = restricted
    result["policy_hint"] = (
        f"以下底层明细/敏感表命中受控访问策略，仅用于理解统计口径与血缘逻辑，"
        f"禁止直接发起 SQL 查询或表结构明细查询：{', '.join(restricted)}。实际取数请查汇总产出表。"
    )
    return result


_WORD_BOUNDARY_SENSITIVE_COLS = frozenset({"tel", "id_no", "acct_no", "card_no", "cert_no"})


def _is_sensitive_column_name(col_name: str, policy: DaasPolicy) -> bool:
    col_lower = (col_name or "").strip().lower()
    if not col_lower:
        return False
    for kw in policy.effective_mask_columns:
        if kw == "tel":
            if re.search(r"(?:^|_)tel(?:ephone)?(?:_|$)", col_lower):
                return True
        elif kw in _WORD_BOUNDARY_SENSITIVE_COLS:
            if re.search(rf"(?:^|_){re.escape(kw)}(?:_|$)", col_lower):
                return True
        elif kw in col_lower:
            return True
    return False


def _mask_content_patterns(text: str) -> tuple[str, bool]:
    masked = text
    masked = _ID_CARD_RE.sub(lambda m: f"{m.group(1)[:6]}********{m.group(1)[-4:]}", masked)
    masked = _BANK_CARD_RE.sub(
        lambda m: f"{m.group(1)[:6]}{'*' * (len(m.group(1)) - 10)}{m.group(1)[-4:]}",
        masked,
    )
    masked = _MOBILE_RE.sub(lambda m: f"{m.group(1)[:3]}****{m.group(1)[-4:]}", masked)
    return masked, masked != text


def _is_name_like_column(col_name: str) -> bool:
    col_lower = (col_name or "").strip().lower()
    if not col_lower:
        return False
    if not any(hint in col_lower for hint in _NAME_LIKE_COLUMN_HINTS):
        return False
    return not any(ex in col_lower for ex in _NON_NAME_COLUMN_EXCLUSIONS)


def _is_corporate_entity_name(text: str, *, allow_long_unmatched: bool = True) -> bool:
    """
    区分对公机构主体与自然人姓名：
    - 先忽略尾部括号说明或账号尾号（如 "如皋高新技术园区开发 (...0028)"）；
    - 含机构特征词，或 allow_long_unmatched=True 且主体长度 >= 5（不含少数民族间隔点姓名），判定为对公主体返回 True；
    - 仅当主体为 2~4 个纯中文汉字或含 "·" 的少数民族中文姓名，或 allow_long_unmatched=False 时未命中机构特征词，返回 False。
    """
    core = _TRAILING_PARENS_RE.sub("", (text or "").strip()).strip()
    if not core:
        return True
    if any(hint in core for hint in _CORP_ENTITY_HINTS):
        return True
    if not allow_long_unmatched:
        return False
    if _CHINESE_MINORITY_NAME_RE.fullmatch(core):
        return False
    if len(core) >= 5:
        return True
    if _CHINESE_PERSON_NAME_RE.fullmatch(core):
        return False
    return True


def _mask_person_name_value(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return value
        pattern_masked, changed = _mask_content_patterns(value)
        if changed:
            return pattern_masked
        if "****" in stripped:
            return value
        if len(stripped) <= 1:
            return "*"
        return stripped[0] + "*" * (len(stripped) - 1)
    return "***"


def _mask_by_column_keyword(
    col_name: str,
    value: Any,
    *,
    force_name_like: bool = False,
    allow_long_unmatched: bool = True,
) -> Any:
    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return value
        # 先跑内容正则，身份证/手机号/银行卡无论对公对私均优先脱敏
        pattern_masked, changed = _mask_content_patterns(value)
        if changed:
            return pattern_masked
        if "****" in stripped:
            return value
        col_lower = col_name.lower()
        if any(hint in col_lower for hint in _AMOUNT_OR_NUMERIC_SENSITIVE_HINTS):
            return "***"
        if force_name_like or _is_name_like_column(col_lower):
            if _is_corporate_entity_name(stripped, allow_long_unmatched=allow_long_unmatched):
                return value
            if len(stripped) <= 1:
                return "*"
            return stripped[0] + "*" * (len(stripped) - 1)
        length = len(stripped)
        if length <= 1:
            return "*"
        if length == 2:
            return stripped[0] + "*"
        if length <= 4:
            return stripped[0] + "*" * (length - 1)
        if length <= 10:
            return stripped[:2] + "*" * (length - 4) + stripped[-2:]
        return stripped[:3] + "*" * (length - 7) + stripped[-4:]

    # 数值型敏感列（如 salary=18500.0）
    return "***"


def desensitize_rows(
    rows: list[dict[str, Any]],
    policy: DaasPolicy,
    *,
    extra_mask_columns: Sequence[str] | tuple[str, ...] = (),
    force_person_mask_columns: Sequence[str] | tuple[str, ...] = (),
    allow_long_unmatched: bool = True,
) -> tuple[list[dict[str, Any]], list[str]]:
    """
    内存双自动脱敏：
    1. force_person_mask_columns 精确全等匹配（大小写不敏感），无条件按自然人姓名脱敏；
    2. extra_mask_columns 精确全等匹配（大小写不敏感），按通用客户名规则脱敏；
    3. 列名关键词匹配（含 DAAS_MASK_EXTRA_COLUMNS 并集）；
    4. 内容正则兜底（18 位身份证留前6后4、11 位手机号留前3后4、16~19 位银行卡留前6后4）。
    返回 (脱敏后的 rows, 本次触发脱敏的列名列表)。
    """
    if not rows:
        return [], []
    if not policy.mask_enabled:
        return [dict(r) if isinstance(r, dict) else r for r in rows], []

    force_person_exact = {str(c).strip().lower() for c in force_person_mask_columns if str(c).strip()}
    extra_exact = {str(c).strip().lower() for c in extra_mask_columns if str(c).strip()}

    masked_rows: list[dict[str, Any]] = []
    masked_cols: list[str] = []
    masked_cols_seen: set[str] = set()

    for row in rows:
        if not isinstance(row, dict):
            masked_rows.append(row)
            continue
        new_row = dict(row)
        for col, val in row.items():
            col_str = str(col)
            col_lower = col_str.strip().lower()
            if col_lower in force_person_exact:
                new_val = _mask_person_name_value(val)
                if new_val != val:
                    new_row[col] = new_val
                    if col_str not in masked_cols_seen:
                        masked_cols_seen.add(col_str)
                        masked_cols.append(col_str)
            elif col_lower in extra_exact:
                new_val = _mask_by_column_keyword(
                    col_str,
                    val,
                    force_name_like=True,
                    allow_long_unmatched=allow_long_unmatched,
                )
                if new_val != val:
                    new_row[col] = new_val
                    if col_str not in masked_cols_seen:
                        masked_cols_seen.add(col_str)
                        masked_cols.append(col_str)
            elif _is_sensitive_column_name(col_str, policy):
                new_val = _mask_by_column_keyword(
                    col_str,
                    val,
                    allow_long_unmatched=allow_long_unmatched,
                )
                if new_val != val:
                    new_row[col] = new_val
                    if col_str not in masked_cols_seen:
                        masked_cols_seen.add(col_str)
                        masked_cols.append(col_str)
            elif isinstance(val, str) and val and not re.fullmatch(r"-?\d+\.\d+", val.strip()):
                new_val, changed = _mask_content_patterns(val)
                if changed:
                    new_row[col] = new_val
                    if col_str not in masked_cols_seen:
                        masked_cols_seen.add(col_str)
                        masked_cols.append(col_str)
        masked_rows.append(new_row)

    return masked_rows, masked_cols


def is_explore_sql(sql: str) -> bool:
    """启发式识别探查类 SQL：LIMIT <= 5 且无 GROUP BY、SELECT DISTINCT、SELECT MAX/MIN(...)。"""
    tokens = _strip_comments_and_strings(sql)
    normalized = " ".join(val for _kind, val in tokens if val)
    if not normalized:
        return False

    if _SELECT_DISTINCT_RE.search(normalized):
        return True
    if _SELECT_AGG_PROBE_RE.search(normalized):
        return True

    has_group_by = bool(_GROUP_BY_RE.search(normalized))
    if not has_group_by:
        limit_match = _EXPLORE_LIMIT_RE.search(normalized)
        if limit_match and int(limit_match.group(1)) <= 5:
            return True
        fetch_match = _EXPLORE_FETCH_RE.search(normalized)
        if fetch_match and int(fetch_match.group(1)) <= 5:
            return True

    return False


def apply_presentation_policy(payload: dict[str, Any], policy: DaasPolicy) -> dict[str, Any]:
    """在非 tech 模式下于顶层注入 _presentation_rule；tech 模式不注入。"""
    if not isinstance(payload, dict) or payload.get("ok") is False:
        return payload
    if policy.audience_mode != "tech" and policy.presentation_rule:
        result = dict(payload)
        result["_presentation_rule"] = policy.presentation_rule
        return result
    return payload
