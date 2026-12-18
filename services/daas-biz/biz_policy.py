# -*- coding: utf-8 -*-
"""daas-biz 业务级表权限（business_acl.json）与行/列权限配置（row_policy.json）加载与判定模块。"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

logger = logging.getLogger("daas-biz.policy")

_RULES_DIR = Path(__file__).resolve().parent / "rules"
_DEFAULT_ACL_PATH = _RULES_DIR / "business_acl.json"
_DEFAULT_ROW_POLICY_PATH = _RULES_DIR / "row_policy.json"

_DEFAULT_EXCLUDE_ROLE_KEYWORDS = (
    "助理",
    "秘书",
    "科员",
    "办事员",
    "见习",
    "实习",
    "项目负责人",
)
_REGEX_META_CHARS = set("^$*+?[](){}|\\")


def _normalize_table_name(raw: str) -> str:
    cleaned = (raw or "").strip()
    if not cleaned:
        return ""
    parts = [p.strip().strip("`\"'") for p in cleaned.split(".")]
    parts = [p for p in parts if p]
    return ".".join(parts).lower()


def _is_regex_pattern(pattern: str) -> bool:
    return any(ch in _REGEX_META_CHARS for ch in pattern)


@dataclass(frozen=True)
class TableMatcher:
    raw: str
    exact: str = ""
    regex: re.Pattern[str] | None = None

    def matches(self, norm_table: str) -> bool:
        if self.regex is not None:
            return bool(self.regex.search(norm_table))
        return bool(self.exact and norm_table == self.exact)


def _compile_table_matcher(raw_pattern: str) -> TableMatcher:
    pat = str(raw_pattern or "").strip()
    if not pat:
        raise ValueError("表匹配规则不可为空字符串")
    if _is_regex_pattern(pat):
        try:
            compiled = re.compile(pat, re.IGNORECASE)
        except re.error as exc:
            raise ValueError(f"非法表名正则表达式 {pat!r}: {exc}") from exc
        return TableMatcher(raw=pat, regex=compiled)
    norm = _normalize_table_name(pat)
    if "." not in norm:
        raise ValueError(f"精确表名必须为两段式 schema.table: {pat!r}")
    return TableMatcher(raw=pat, exact=norm)


@dataclass(frozen=True)
class ScopeRule:
    users: frozenset[str]
    dept_codes: frozenset[str]
    role_keywords: tuple[str, ...]
    exclude_role_keywords: tuple[str, ...] = ()


@dataclass(frozen=True)
class TableGrant:
    groups: tuple[str, ...]
    matchers: tuple[TableMatcher, ...]
    users: frozenset[str]
    dept_codes: frozenset[str]
    role_keywords: tuple[str, ...]
    min_seclevel: int


@dataclass(frozen=True)
class AclSnapshot:
    mtime_ns: int
    self_fallback_to_org_when_no_work_col: bool
    allowed_datasources: frozenset[str]
    bank_rule: ScopeRule
    org_rule: ScopeRule
    self_rule: ScopeRule
    table_groups: dict[str, tuple[TableMatcher, ...]]
    table_grants: tuple[TableGrant, ...]
    default_public_matchers: tuple[TableMatcher, ...]
    default_public_exact: frozenset[str]


@dataclass(frozen=True)
class TableRowPolicy:
    table_name: str
    level: str
    org_col: str
    work_col: str
    tenant_col: str
    tenant_val: str
    mask_cols: tuple[str, ...]


@dataclass(frozen=True)
class RowPolicySnapshot:
    mtime_ns: int
    org_tree_table: str
    org_tree_id_col: str
    org_tree_parent_col: str
    org_tree_ttl_seconds: int
    tables: dict[str, TableRowPolicy]


def _str_set(items: Any) -> frozenset[str]:
    if not isinstance(items, list):
        return frozenset()
    return frozenset(str(x).strip() for x in items if str(x).strip())


def _str_tuple(items: Any) -> tuple[str, ...]:
    if not isinstance(items, list):
        return ()
    return tuple(str(x).strip() for x in items if str(x).strip())


def parse_seclevel(raw: Any) -> int:
    """将 UserContext.seclevel 显式转为 int，空值或非数字返回 -1（Fail-Closed）。"""
    if raw is None or isinstance(raw, bool):
        return -1
    text = str(raw).strip()
    if not text:
        return -1
    try:
        return int(text)
    except ValueError:
        return -1


def _parse_acl_json(raw_text: str, mtime_ns: int) -> AclSnapshot:
    data = json.loads(raw_text)
    if not isinstance(data, dict):
        raise ValueError("business_acl.json 根节点必须为 JSON 对象")

    allowed_ds_raw = data.get("allowed_datasources")
    if allowed_ds_raw is None:
        allowed_ds = frozenset({"daas"})
    elif isinstance(allowed_ds_raw, list):
        allowed_ds = frozenset(str(x).strip().lower() for x in allowed_ds_raw if str(x).strip())
    else:
        raise ValueError("allowed_datasources 必须为数组")

    scope_cfg = data.get("scope_rules")
    if not isinstance(scope_cfg, dict):
        raise ValueError("缺少 scope_rules 配置节")

    bank_raw = scope_cfg.get("bank") or {}
    org_raw = scope_cfg.get("org") or {}
    self_raw = scope_cfg.get("self") or {}
    if not all(isinstance(x, dict) for x in (bank_raw, org_raw, self_raw)):
        raise ValueError("scope_rules 各档位必须为 JSON 对象")

    bank_kw = _str_tuple(bank_raw.get("role_keywords"))
    if bank_kw:
        raise ValueError("安全红线禁止在 scope_rules.bank 中配置 role_keywords 模糊匹配")

    bank_rule = ScopeRule(
        users=_str_set(bank_raw.get("users")),
        dept_codes=_str_set(bank_raw.get("dept_codes")),
        role_keywords=(),
    )
    exclude_kw_raw = org_raw.get("exclude_role_keywords")
    if exclude_kw_raw is None:
        exclude_kw = _DEFAULT_EXCLUDE_ROLE_KEYWORDS
    elif isinstance(exclude_kw_raw, list):
        exclude_kw = tuple(str(x).strip() for x in exclude_kw_raw if str(x).strip())
    else:
        raise ValueError("scope_rules.org.exclude_role_keywords 必须为数组")

    org_rule = ScopeRule(
        users=_str_set(org_raw.get("users")),
        dept_codes=_str_set(org_raw.get("dept_codes")),
        role_keywords=_str_tuple(org_raw.get("role_keywords")),
        exclude_role_keywords=exclude_kw,
    )
    self_rule = ScopeRule(
        users=_str_set(self_raw.get("users")),
        dept_codes=_str_set(self_raw.get("dept_codes")),
        role_keywords=_str_tuple(self_raw.get("role_keywords")),
    )

    # 同一工号出现在多个 scope_rules.users 中视为配置冲突，拒绝加载
    seen_users: dict[str, str] = {}
    for tier_name, tier_rule in (("bank", bank_rule), ("org", org_rule), ("self", self_rule)):
        for uid in tier_rule.users:
            if uid in seen_users:
                raise ValueError(
                    f"scope_rules 冲突：工号 {uid!r} 同时出现在 {seen_users[uid]} 与 {tier_name} 档"
                )
            seen_users[uid] = tier_name

    groups_raw = data.get("table_groups") or {}
    if not isinstance(groups_raw, dict):
        raise ValueError("table_groups 必须为 JSON 对象")
    table_groups: dict[str, tuple[TableMatcher, ...]] = {}
    for gname, patterns in groups_raw.items():
        clean_g = str(gname).strip()
        if not clean_g or not isinstance(patterns, list):
            raise ValueError(f"table_groups[{gname!r}] 必须为非空键名及列表")
        table_groups[clean_g] = tuple(_compile_table_matcher(p) for p in patterns)

    grants_raw = data.get("table_grants") or []
    if not isinstance(grants_raw, list):
        raise ValueError("table_grants 必须为数组")
    grants: list[TableGrant] = []
    for idx, item in enumerate(grants_raw):
        if not isinstance(item, dict):
            raise ValueError(f"table_grants[{idx}] 必须为 JSON 对象")
        g_names = _str_tuple(item.get("groups"))
        for g_name in g_names:
            if g_name not in table_groups:
                raise ValueError(f"table_grants[{idx}] 引用了未定义的 table_groups: {g_name!r}")
        direct_tables = item.get("tables") or []
        if not isinstance(direct_tables, list):
            raise ValueError(f"table_grants[{idx}].tables 必须为数组")
        matchers = tuple(_compile_table_matcher(p) for p in direct_tables)
        raw_min_sec = item.get("min_seclevel", 0)
        try:
            min_sec = int(raw_min_sec)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"table_grants[{idx}].min_seclevel 非法: {raw_min_sec!r}") from exc
        grants.append(
            TableGrant(
                groups=g_names,
                matchers=matchers,
                users=_str_set(item.get("users")),
                dept_codes=_str_set(item.get("dept_codes")),
                role_keywords=_str_tuple(item.get("role_keywords")),
                min_seclevel=min_sec,
            )
        )

    pub_raw = data.get("default_public_tables") or []
    if not isinstance(pub_raw, list):
        raise ValueError("default_public_tables 必须为数组")
    pub_matchers = tuple(_compile_table_matcher(p) for p in pub_raw)
    pub_exact = frozenset(m.exact for m in pub_matchers if m.exact)

    return AclSnapshot(
        mtime_ns=mtime_ns,
        self_fallback_to_org_when_no_work_col=bool(data.get("self_fallback_to_org_when_no_work_col", False)),
        allowed_datasources=allowed_ds,
        bank_rule=bank_rule,
        org_rule=org_rule,
        self_rule=self_rule,
        table_groups=table_groups,
        table_grants=tuple(grants),
        default_public_matchers=pub_matchers,
        default_public_exact=pub_exact,
    )


def _parse_row_policy_json(raw_text: str, mtime_ns: int) -> RowPolicySnapshot:
    data = json.loads(raw_text)
    if not isinstance(data, dict):
        raise ValueError("row_policy.json 根节点必须为 JSON 对象")

    ot_cfg = data.get("org_tree_query") or {}
    if not isinstance(ot_cfg, dict):
        raise ValueError("org_tree_query 必须为 JSON 对象")
    ot_table = _normalize_table_name(str(ot_cfg.get("table") or "db2admin.ss_dept")) or "db2admin.ss_dept"
    ot_id_col = str(ot_cfg.get("id_col") or "id").strip() or "id"
    ot_parent_col = str(ot_cfg.get("parent_col") or "parent_id").strip() or "parent_id"
    try:
        ot_ttl = max(30, int(ot_cfg.get("ttl_seconds") or 3600))
    except (TypeError, ValueError):
        ot_ttl = 3600

    tables_raw = data.get("tables")
    if not isinstance(tables_raw, dict):
        raise ValueError("row_policy.json 缺少 tables 对象")

    parsed_tables: dict[str, TableRowPolicy] = {}
    for raw_name, cfg in tables_raw.items():
        norm_name = _normalize_table_name(str(raw_name))
        if not norm_name or not isinstance(cfg, dict):
            continue
        raw_level = str(cfg.get("level") or "").strip().upper()
        if raw_level not in {"", "A", "C"}:
            # 容忍其他非 A/C 标记或缺失，一律视作无行级列配置
            raw_level = ""
        org_col = str(cfg.get("org_col") or "").strip()
        work_col = str(cfg.get("work_col") or "").strip()
        tenant_col = str(cfg.get("tenant_col") or "").strip()
        tenant_val = str(cfg.get("tenant_val") or "").strip()
        mask_cols_raw = cfg.get("mask_cols") or []
        mask_cols = tuple(str(c).strip() for c in mask_cols_raw if str(c).strip()) if isinstance(mask_cols_raw, list) else ()
        parsed_tables[norm_name] = TableRowPolicy(
            table_name=norm_name,
            level=raw_level,
            org_col=org_col,
            work_col=work_col,
            tenant_col=tenant_col,
            tenant_val=tenant_val,
            mask_cols=mask_cols,
        )

    return RowPolicySnapshot(
        mtime_ns=mtime_ns,
        org_tree_table=ot_table,
        org_tree_id_col=ot_id_col,
        org_tree_parent_col=ot_parent_col,
        org_tree_ttl_seconds=ot_ttl,
        tables=parsed_tables,
    )


class BizPolicyManager:
    """支持 mtime 热重载且故障保留旧快照的业务权限策略管理器。"""

    def __init__(self) -> None:
        self._acl_snapshot: AclSnapshot | None = None
        self._row_snapshot: RowPolicySnapshot | None = None
        self._acl_seen_mtime: int | None = None
        self._row_seen_mtime: int | None = None
        self._cold_start_error: str | None = None

    @staticmethod
    def _acl_path() -> Path:
        raw = os.getenv("DAAS_BUSINESS_ACL_PATH", "").strip()
        return Path(raw) if raw else _DEFAULT_ACL_PATH

    @staticmethod
    def _row_policy_path() -> Path:
        raw = os.getenv("DAAS_ROW_POLICY_PATH", "").strip()
        return Path(raw) if raw else _DEFAULT_ROW_POLICY_PATH

    def clear_snapshots(self) -> None:
        self._acl_snapshot = None
        self._row_snapshot = None
        self._acl_seen_mtime = None
        self._row_seen_mtime = None
        self._cold_start_error = None

    def ensure_loaded_or_error(self) -> str | None:
        """确保 ACL 与 RowPolicy 已加载并在 mtime 变化时热加载；冷启动失败返回错误信息。"""
        acl_err = self._reload_acl_if_needed()
        row_err = self._reload_row_policy_if_needed()
        if self._acl_snapshot is None or self._row_snapshot is None:
            self._cold_start_error = acl_err or row_err or "daas-biz 权限配置未加载"
            return self._cold_start_error
        self._cold_start_error = None
        return None

    def _reload_acl_if_needed(self) -> str | None:
        path = self._acl_path()
        try:
            stat = path.stat()
            mtime_ns = int(stat.st_mtime_ns)
        except OSError as exc:
            msg = f"无法读取 business_acl.json ({path}): {exc}"
            logger.error(msg)
            return msg

        if self._acl_snapshot is not None and self._acl_seen_mtime == mtime_ns:
            return None
        try:
            raw_text = path.read_text(encoding="utf-8")
            snap = _parse_acl_json(raw_text, mtime_ns)
            self._acl_snapshot = snap
            self._acl_seen_mtime = mtime_ns
            return None
        except Exception as exc:
            msg = f"加载 business_acl.json 失败 ({path}): {exc}"
            logger.error(msg)
            # 热加载失败记录 mtime 并保留旧快照（冷启动无旧快照时会返回错误拒绝服务）
            if self._acl_snapshot is not None:
                self._acl_seen_mtime = mtime_ns
            return msg

    def _reload_row_policy_if_needed(self) -> str | None:
        path = self._row_policy_path()
        try:
            stat = path.stat()
            mtime_ns = int(stat.st_mtime_ns)
        except OSError as exc:
            msg = f"无法读取 row_policy.json ({path}): {exc}"
            logger.error(msg)
            return msg

        if self._row_snapshot is not None and self._row_seen_mtime == mtime_ns:
            return None
        try:
            raw_text = path.read_text(encoding="utf-8")
            snap = _parse_row_policy_json(raw_text, mtime_ns)
            self._row_snapshot = snap
            self._row_seen_mtime = mtime_ns
            return None
        except Exception as exc:
            msg = f"加载 row_policy.json 失败 ({path}): {exc}"
            logger.error(msg)
            if self._row_snapshot is not None:
                self._row_seen_mtime = mtime_ns
            return msg

    @property
    def acl(self) -> AclSnapshot:
        err = self.ensure_loaded_or_error()
        if err or self._acl_snapshot is None:
            raise RuntimeError(err or "business_acl.json 未加载")
        return self._acl_snapshot

    @property
    def row_policy(self) -> RowPolicySnapshot:
        err = self.ensure_loaded_or_error()
        if err or self._row_snapshot is None:
            raise RuntimeError(err or "row_policy.json 未加载")
        return self._row_snapshot

    def resolve_user_scope(self, user_ctx: Any) -> str:
        """
        三档 Scope 判定：
        1. 个人工号直配 users（防多档冲突后按最小权限 self > org > bank）；
        2. 部门/岗位规则按 bank > org > self（org 受 exclude_role_keywords 限制，bank 禁用 role_keywords）；
        3. 未命中默认兜底 self。
        """
        snap = self.acl
        uid = str(getattr(user_ctx, "user_id", "") or "").strip()
        dept = str(getattr(user_ctx, "dept_code", "") or getattr(user_ctx, "org_code", "") or "").strip()
        role = str(getattr(user_ctx, "role", "") or "").strip()

        if uid:
            if uid in snap.self_rule.users:
                return "self"
            if uid in snap.org_rule.users:
                return "org"
            if uid in snap.bank_rule.users:
                return "bank"

        # 2. 部门与岗位规则：bank > org > self
        if dept and dept in snap.bank_rule.dept_codes:
            return "bank"

        if dept and dept in snap.org_rule.dept_codes:
            return "org"
        if role and snap.org_rule.role_keywords:
            excluded = any(ex in role for ex in snap.org_rule.exclude_role_keywords)
            if not excluded and any(kw in role for kw in snap.org_rule.role_keywords):
                return "org"

        if dept and dept in snap.self_rule.dept_codes:
            return "self"
        if role and any(kw in role for kw in snap.self_rule.role_keywords):
            return "self"

        return "self"

    def is_datasource_allowed(self, datasource: str, _user_ctx: Any = None) -> bool:
        clean_ds = (datasource or "").strip().lower()
        if not clean_ds:
            return False
        return clean_ds in self.acl.allowed_datasources

    def is_public_table(self, table_name: str) -> bool:
        norm = _normalize_table_name(table_name)
        if not norm:
            return False
        return any(m.matches(norm) for m in self.acl.default_public_matchers)

    def _grant_applies_to_user(self, grant: TableGrant, user_ctx: Any) -> bool:
        uid = str(getattr(user_ctx, "user_id", "") or "").strip()
        dept = str(getattr(user_ctx, "dept_code", "") or getattr(user_ctx, "org_code", "") or "").strip()
        role = str(getattr(user_ctx, "role", "") or "").strip()
        user_sec = parse_seclevel(getattr(user_ctx, "seclevel", ""))
        if grant.min_seclevel > 0 and user_sec < grant.min_seclevel:
            return False

        has_subject_filter = bool(grant.users or grant.dept_codes or grant.role_keywords)
        if not has_subject_filter:
            return True
        if uid and uid in grant.users:
            return True
        if dept and dept in grant.dept_codes:
            return True
        if role and any(kw in role for kw in grant.role_keywords):
            return True
        return False

    def is_table_allowed(self, table_name: str, user_ctx: Any) -> bool:
        norm = _normalize_table_name(table_name)
        if not norm or "." not in norm:
            return False
        snap = self.acl
        if self.is_public_table(norm):
            return True
        for grant in snap.table_grants:
            if not self._grant_applies_to_user(grant, user_ctx):
                continue
            if any(m.matches(norm) for m in grant.matchers):
                return True
            for gname in grant.groups:
                if any(m.matches(norm) for m in snap.table_groups.get(gname, ())):
                    return True
        return False

    def make_table_checker(self, user_ctx: Any) -> Callable[[str], bool]:
        return lambda tbl: self.is_table_allowed(tbl, user_ctx)

    def list_authorized_tables(
        self,
        user_ctx: Any,
        *,
        datasource: str,
        schema: str | None = None,
        keyword: str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        row_snap = self.row_policy
        acl_snap = self.acl
        candidate_set = set(row_snap.tables.keys()) | set(acl_snap.default_public_exact)
        for matchers in acl_snap.table_groups.values():
            candidate_set.update(m.exact for m in matchers if m.exact)
        for grant in acl_snap.table_grants:
            candidate_set.update(m.exact for m in grant.matchers if m.exact)
        candidates = sorted(candidate_set)
        clean_schema = (schema or "").strip().lower()
        clean_kw = (keyword or "").strip().lower()

        matched: list[dict[str, Any]] = []
        for tbl in candidates:
            if not self.is_table_allowed(tbl, user_ctx):
                continue
            if clean_schema and not tbl.startswith(f"{clean_schema}."):
                continue
            if clean_kw and clean_kw not in tbl:
                continue
            rpol = row_snap.tables.get(tbl)
            entry: dict[str, Any] = {
                "table_name": tbl,
                "table_type": "table",
                "row_level": rpol.level if rpol and rpol.level else ("PUBLIC" if self.is_public_table(tbl) else "NONE"),
            }
            if rpol:
                if rpol.org_col:
                    entry["org_col"] = rpol.org_col
                if rpol.work_col:
                    entry["work_col"] = rpol.work_col
                if rpol.tenant_col:
                    entry["tenant_col"] = rpol.tenant_col
                if rpol.mask_cols:
                    entry["masked_columns"] = list(rpol.mask_cols)
            matched.append(entry)

        total = len(matched)
        sliced = matched[:limit]
        return {
            "ok": True,
            "datasource": datasource,
            "count": len(sliced),
            "total_authorized": total,
            "truncated": total > limit,
            "tables": sliced,
        }
