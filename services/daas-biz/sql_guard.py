# -*- coding: utf-8 -*-
"""daas-biz 基于 sqlglot (hive 方言) 的四层 SQL 安全守卫与顶层 WHERE/ON 注入引擎。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import sqlglot
from sqlglot import exp

from biz_policy import BizPolicyManager, TableRowPolicy
from org_tree import OrgTreeManager, is_valid_org_or_work_code

_DIALECT = "hive"
_ASCII_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ORACLE_OUTER_RE = re.compile(r"\(\+\)")
_SQL_RESERVED_WORDS = frozenset({
    "all", "alter", "and", "as", "asc", "between", "by", "case", "cast", "create",
    "cross", "current", "date", "delete", "desc", "distinct", "drop", "else", "end",
    "exists", "false", "fetch", "for", "from", "full", "group", "having", "in", "inner",
    "insert", "intersect", "into", "is", "join", "left", "like", "limit", "natural",
    "not", "null", "on", "or", "order", "outer", "qualify", "right", "role", "select",
    "set", "table", "then", "time", "true", "union", "update", "user", "using",
    "values", "when", "where", "window", "with", "year", "month", "day",
})


@dataclass(frozen=True)
class SqlGuardResult:
    ok: bool
    hit_scope: str
    tables_hit: tuple[str, ...] = ()
    rewritten_sql: str = ""
    force_person_mask_columns: tuple[str, ...] = ()
    denial_reason: str = ""
    refusal: dict[str, Any] | None = None


@dataclass
class _TableSourceInfo:
    kind: str  # "physical" | "cte" | "subquery"
    alias: str  # 小写用于查重/定位，物理表无别名时为空串
    raw_alias: str  # 保留原始别名大小写
    norm_table: str = ""
    is_left_join_right: bool = False
    join_node: exp.Join | None = None
    virtual_taint_cols: dict[str, bool] | None = None


def _refusal(
    *,
    message: str,
    retryable: bool,
    blocked_tables: list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    return {
        "ok": False,
        "error_code": "READONLY_VIOLATION",
        "policy_blocked": True,
        "retryable": retryable,
        "blocked_tables": [str(t) for t in blocked_tables if str(t).strip()],
        "message": message,
    }


def _make_ident(name: str) -> exp.Identifier:
    clean = name.strip()
    is_plain_ascii = bool(_ASCII_IDENT_RE.fullmatch(clean)) and clean.lower() not in _SQL_RESERVED_WORDS
    return exp.Identifier(this=clean, quoted=not is_plain_ascii)


def _make_col(alias: str, col_name: str) -> exp.Column:
    ident = _make_ident(col_name)
    if alias:
        return exp.Column(this=ident, table=_make_ident(alias))
    return exp.Column(this=ident)


def _and_combine(exprs: list[exp.Expression]) -> exp.Expression:
    cur = exprs[0]
    for item in exprs[1:]:
        cur = exp.And(this=cur, expression=item)
    return cur


def _or_combine(exprs: list[exp.Expression]) -> exp.Expression:
    cur = exprs[0]
    for item in exprs[1:]:
        cur = exp.Or(this=cur, expression=item)
    return cur


def _build_in_predicate(col_expr: exp.Column, codes: tuple[str, ...]) -> exp.Expression:
    if len(codes) == 1:
        return exp.EQ(this=col_expr, expression=exp.Literal.string(codes[0]))
    if len(codes) <= 1000:
        return exp.In(this=col_expr, expressions=[exp.Literal.string(c) for c in codes])
    chunks: list[exp.Expression] = []
    for start in range(0, len(codes), 1000):
        part = codes[start : start + 1000]
        chunks.append(
            exp.In(
                this=col_expr.copy(),
                expressions=[exp.Literal.string(c) for c in part],
            )
        )
    return exp.Paren(this=_or_combine(chunks))


def _iter_expr_nodes_in_scope(root: exp.Expression | None):
    """遍历当前表达式树，遇到嵌套 Select / Union / Subquery 时停止下钻（各作用域独立检查）。"""
    if root is None:
        return
    stack = [root]
    while stack:
        node = stack.pop()
        if isinstance(node, (exp.Select, exp.Union)):
            continue
        yield node
        for arg_val in node.args.values():
            if isinstance(arg_val, exp.Expression):
                stack.append(arg_val)
            elif isinstance(arg_val, list):
                for item in arg_val:
                    if isinstance(item, exp.Expression):
                        stack.append(item)


def _find_nested_queries_in_expr(root: exp.Expression | None) -> list[exp.Select | exp.Union]:
    """收集表达式（如 WHERE/SELECT/HAVING/ON 中的标量/EXISTS/IN 子查询）里的直接嵌套查询节点。"""
    if root is None:
        return []
    found: list[exp.Select | exp.Union] = []
    stack = [root]
    while stack:
        node = stack.pop()
        if isinstance(node, (exp.Select, exp.Union)):
            found.append(node)
            continue
        for arg_val in node.args.values():
            if isinstance(arg_val, exp.Expression):
                stack.append(arg_val)
            elif isinstance(arg_val, list):
                for item in arg_val:
                    if isinstance(item, exp.Expression):
                        stack.append(item)
    return found


def _extract_positional_index(expr: exp.Expression | None) -> int:
    """解析 ORDER BY / GROUP BY 中的 1-based 位置序号，非整型字面量返回 -1。"""
    cur = expr
    while isinstance(cur, exp.Paren):
        cur = cur.this
    if isinstance(cur, exp.Literal) and cur.is_int:
        try:
            return int(str(cur.this)) - 1
        except ValueError:
            return -1
    return -1


class BizSqlGuard:
    """结合 BizPolicyManager 与 OrgTreeManager 执行四层 SQL 安全校验与 AST 注入。"""

    def __init__(self, policy_mgr: BizPolicyManager, org_tree_mgr: OrgTreeManager) -> None:
        self.policy_mgr = policy_mgr
        self.org_tree_mgr = org_tree_mgr

    async def validate_and_rewrite_sql(
        self,
        sql: str,
        *,
        datasource: str,
        user_ctx: Any,
        call_sp_manager: Callable[[str, str, int], Awaitable[dict[str, Any]]],
    ) -> SqlGuardResult:
        del datasource  # datasource 白名单已在入口完成检查
        hit_scope = self.policy_mgr.resolve_user_scope(user_ctx)

        if _ORACLE_OUTER_RE.search(sql or ""):
            return self._deny(
                hit_scope,
                "禁止使用 Oracle 旧式 (+) 外连接语法，请改写为标准 LEFT JOIN ... ON ...",
                retryable=True,
            )

        try:
            statements = sqlglot.parse(sql, read=_DIALECT)
        except Exception as exc:
            return self._deny(
                hit_scope,
                f"SQL 语法无法被星环方言解析，请检查语法后重试：{exc}",
                retryable=True,
            )

        non_empty = [stmt for stmt in statements if stmt is not None]
        if len(non_empty) != 1:
            return self._deny(
                hit_scope,
                "仅允许执行单条只读 SELECT 查询，禁止多语句或空语句。",
                retryable=False,
            )

        root = non_empty[0]
        if not isinstance(root, (exp.Select, exp.Union)):
            return self._deny(
                hit_scope,
                f"仅允许执行只读 SELECT 查询，禁止 {type(root).__name__} 语句。",
                retryable=False,
            )

        tables_hit: list[str] = []
        tables_seen: set[str] = set()
        org_subtree_cache: dict[str, tuple[str, ...]] = {}

        async def _get_org_codes() -> tuple[tuple[str, ...] | None, SqlGuardResult | None]:
            dept_code = str(getattr(user_ctx, "dept_code", "") or getattr(user_ctx, "org_code", "") or "").strip()
            if dept_code in org_subtree_cache:
                return org_subtree_cache[dept_code], None
            rpol_snap = self.policy_mgr.row_policy
            subtree = await self.org_tree_mgr.resolve_org_subtree(
                dept_code,
                table=rpol_snap.org_tree_table,
                id_col=rpol_snap.org_tree_id_col,
                parent_col=rpol_snap.org_tree_parent_col,
                ttl_seconds=rpol_snap.org_tree_ttl_seconds,
                call_sp_manager=call_sp_manager,
            )
            if not subtree.ok:
                return None, self._deny(hit_scope, subtree.error_message, retryable=True)
            org_subtree_cache[dept_code] = subtree.codes
            return subtree.codes, None

        async def _process_query(
            node: exp.Select | exp.Union,
            cte_taints: dict[str, dict[str, bool]],
            outer_scopes: tuple[dict[str, dict[str, bool]], ...] = (),
        ) -> tuple[list[tuple[str, bool]] | None, SqlGuardResult | None]:
            if isinstance(node, exp.Union):
                # 先处理挂在 Union 上的 WITH（若有）
                local_ctes = dict(cte_taints)
                with_node = node.args.get("with") or node.args.get("with_")
                if isinstance(with_node, exp.With):
                    for cte in with_node.expressions:
                        if isinstance(cte, exp.CTE) and cte.this is not None:
                            cte_cols, err_res = await _process_query(cte.this, local_ctes)
                            if err_res is not None:
                                return None, err_res
                            local_ctes[cte.alias_or_name.lower()] = {
                                cname.lower(): tainted for cname, tainted in (cte_cols or ()) if cname
                            }

                left_cols, err_l = await _process_query(node.left, local_ctes, outer_scopes)
                if err_l is not None:
                    return None, err_l
                right_cols, err_r = await _process_query(node.right, local_ctes, outer_scopes)
                if err_r is not None:
                    return None, err_r

                merged: list[tuple[str, bool]] = []
                l_list = left_cols or []
                r_list = right_cols or []
                for idx in range(max(len(l_list), len(r_list))):
                    lname, ltaint = l_list[idx] if idx < len(l_list) else ("", False)
                    _rname, rtaint = r_list[idx] if idx < len(r_list) else ("", False)
                    merged.append((lname, ltaint or rtaint))
                return merged, None

            # --- exp.Select ---
            local_ctes = dict(cte_taints)
            with_node = node.args.get("with") or node.args.get("with_")
            if isinstance(with_node, exp.With):
                for cte in with_node.expressions:
                    if isinstance(cte, exp.CTE) and cte.this is not None:
                        cte_cols, err_res = await _process_query(cte.this, local_ctes)
                        if err_res is not None:
                            return None, err_res
                        local_ctes[cte.alias_or_name.lower()] = {
                            cname.lower(): tainted for cname, tainted in (cte_cols or ()) if cname
                        }

            # 1. 校验 JOIN 语法红线并收集当前 Select 直接引用的源
            sources: list[_TableSourceInfo] = []
            raw_from = node.args.get("from") or node.args.get("from_")
            from_items: list[tuple[exp.Expression, bool, exp.Join | None]] = []
            if isinstance(raw_from, exp.From) and raw_from.this is not None:
                from_items.append((raw_from.this, False, None))
            for join in node.args.get("joins") or []:
                if not isinstance(join, exp.Join):
                    continue
                side = (join.side or "").strip().upper()
                kind = (join.kind or "").strip().upper()
                has_using = bool(join.args.get("using"))
                has_on = bool(join.args.get("on"))
                if has_using or side in {"RIGHT", "FULL"} or kind in {"NATURAL", "CROSS"} or not has_on:
                    return None, self._deny(
                        hit_scope,
                        "仅支持显式 INNER JOIN ... ON ... 与 LEFT JOIN ... ON ...，禁止 RIGHT/FULL/NATURAL/CROSS/USING 及逗号隐式连接。",
                        retryable=True,
                    )
                if side not in {"", "LEFT"} or kind not in {"", "INNER", "OUTER"}:
                    return None, self._deny(
                        hit_scope,
                        "仅支持显式 INNER JOIN 与 LEFT JOIN，请改写 SQL 连接语法。",
                        retryable=True,
                    )
                if join.this is not None:
                    from_items.append((join.this, side == "LEFT", join))

            for src_expr, is_left_right, join_node in from_items:
                if isinstance(src_expr, exp.Table):
                    catalog = (src_expr.catalog or "").strip('`" ')
                    db = (src_expr.db or "").strip('`" ')
                    name = (src_expr.name or "").strip('`" ')
                    raw_alias = (src_expr.alias or "").strip('`" ')
                    if not catalog and not db and name.lower() in local_ctes:
                        sources.append(
                            _TableSourceInfo(
                                kind="cte",
                                alias=(raw_alias or name).lower(),
                                raw_alias=raw_alias or name,
                                virtual_taint_cols=dict(local_ctes[name.lower()]),
                            )
                        )
                        continue

                    if catalog or not db or not name:
                        return None, self._deny(
                            hit_scope,
                            f"物理表 {src_expr.sql(dialect=_DIALECT)!r} 必须显式写成两段式 schema.table，禁止省略库名或使用三段式。",
                            retryable=True,
                        )
                    norm_tbl = f"{db.lower()}.{name.lower()}"
                    if norm_tbl not in tables_seen:
                        tables_seen.add(norm_tbl)
                        tables_hit.append(norm_tbl)

                    if not self.policy_mgr.is_table_allowed(norm_tbl, user_ctx):
                        return None, self._deny(
                            hit_scope,
                            f"当前账号未获表 '{norm_tbl}' 的访问授权，禁止查询。",
                            retryable=False,
                            blocked_tables=[norm_tbl],
                        )
                    sources.append(
                        _TableSourceInfo(
                            kind="physical",
                            alias=raw_alias.lower(),
                            raw_alias=raw_alias,
                            norm_table=norm_tbl,
                            is_left_join_right=is_left_right,
                            join_node=join_node,
                        )
                    )
                elif isinstance(src_expr, exp.Subquery) and src_expr.this is not None:
                    sub_cols, err_sub = await _process_query(src_expr.this, local_ctes)
                    if err_sub is not None:
                        return None, err_sub
                    raw_alias = (src_expr.alias or "").strip('`" ')
                    sources.append(
                        _TableSourceInfo(
                            kind="subquery",
                            alias=raw_alias.lower(),
                            raw_alias=raw_alias,
                            virtual_taint_cols={cname.lower(): t for cname, t in (sub_cols or ()) if cname},
                        )
                    )
                else:
                    return None, self._deny(
                        hit_scope,
                        "不支持的表数据源表达式，请改用标准 schema.table 查询。",
                        retryable=True,
                    )

            # 2. 多表/自连接必须显式唯一别名
            if len(sources) > 1:
                seen_aliases: set[str] = set()
                for src in sources:
                    if src.kind == "physical" and not src.alias:
                        return None, self._deny(
                            hit_scope,
                            f"多表关联或自连接查询中，表 '{src.norm_table}' 必须指定显式唯一别名（如 a、b）。",
                            retryable=True,
                        )
                    if src.alias:
                        if src.alias in seen_aliases:
                            return None, self._deny(
                                hit_scope,
                                f"多表关联存在重复别名 '{src.raw_alias}'，请为每张表指定唯一别名。",
                                retryable=True,
                            )
                        seen_aliases.add(src.alias)

            # 3. 禁止投影中的 SELECT * / alias.*（放行 COUNT(*)）
            for proj in node.expressions:
                if isinstance(proj, exp.Star) or (
                    isinstance(proj, exp.Column) and isinstance(proj.this, exp.Star)
                ):
                    return None, self._deny(
                        hit_scope,
                        "业务问数严禁使用 SELECT * 或 表别名.*，请显式列出需要查询的业务字段。",
                        retryable=True,
                    )

            # 4. 为当前 Select 中的所有物理表生成行级与租户约束（暂存，待白名单检查后统一注入）
            row_snap = self.policy_mgr.row_policy
            where_preds: list[exp.Expression] = []
            join_on_preds: list[tuple[exp.Join, list[exp.Expression]]] = []
            uid = str(getattr(user_ctx, "user_id", "") or "").strip()
            dept_code = str(getattr(user_ctx, "dept_code", "") or getattr(user_ctx, "org_code", "") or "").strip()

            source_taint_map: dict[str, dict[str, bool]] = {}
            for src in sources:
                if src.kind in {"cte", "subquery"}:
                    source_taint_map[src.alias] = dict(src.virtual_taint_cols or {})
                    continue

                rpol: TableRowPolicy | None = row_snap.tables.get(src.norm_table)
                taints = {col.lower(): True for col in rpol.mask_cols} if rpol else {}
                source_taint_map[src.alias] = taints
                if not src.alias:
                    # 单表无别名时允许通过 表名.列 或 schema.表名.列 限定引用，需同步注册避免绕过第 4 层检查
                    short_tbl = src.norm_table.split(".")[-1]
                    source_taint_map.setdefault(short_tbl, taints)
                    source_taint_map.setdefault(src.norm_table, taints)

                is_public = self.policy_mgr.is_public_table(src.norm_table)
                has_row_level = bool(rpol and rpol.level in {"A", "C"})
                if not has_row_level and not is_public and hit_scope != "bank":
                    return None, self._deny(
                        hit_scope,
                        f"表 '{src.norm_table}' 未配置行级权限维度且非公开表，当前权限档位（{hit_scope}）禁止访问。",
                        retryable=False,
                        blocked_tables=[src.norm_table],
                    )

                col_qualifier = src.raw_alias if len(sources) > 1 or src.raw_alias else ""
                table_preds: list[exp.Expression] = []

                if rpol and rpol.tenant_col and rpol.tenant_val:
                    table_preds.append(
                        exp.EQ(
                            this=_make_col(col_qualifier, rpol.tenant_col),
                            expression=exp.Literal.string(rpol.tenant_val),
                        )
                    )

                if has_row_level and rpol is not None:
                    if hit_scope == "org":
                        if rpol.org_col:
                            codes, err_org = await _get_org_codes()
                            if err_org is not None:
                                return None, err_org
                            assert codes is not None
                            table_preds.append(_build_in_predicate(_make_col(col_qualifier, rpol.org_col), codes))
                        elif rpol.level == "C":
                            return None, self._deny(
                                hit_scope,
                                f"表 '{src.norm_table}' 仅支持按个人工号维度查询，不支持机构范围查询。",
                                retryable=False,
                                blocked_tables=[src.norm_table],
                            )
                    elif hit_scope == "self":
                        if rpol.work_col:
                            if not is_valid_org_or_work_code(uid):
                                return None, self._deny(
                                    hit_scope,
                                    "当前用户工号格式不合法，无法执行个人范围过滤。",
                                    retryable=False,
                                )
                            table_preds.append(
                                exp.EQ(
                                    this=_make_col(col_qualifier, rpol.work_col),
                                    expression=exp.Literal.string(uid),
                                )
                            )
                        elif rpol.org_col:
                            if self.policy_mgr.acl.self_fallback_to_org_when_no_work_col:
                                if not is_valid_org_or_work_code(dept_code):
                                    return None, self._deny(
                                        hit_scope,
                                        "当前用户缺少合法机构码，无法退化机构范围过滤。",
                                        retryable=False,
                                    )
                                table_preds.append(
                                    exp.EQ(
                                        this=_make_col(col_qualifier, rpol.org_col),
                                        expression=exp.Literal.string(dept_code),
                                    )
                                )
                            else:
                                return None, self._deny(
                                    hit_scope,
                                    f"表 '{src.norm_table}' 仅支持按机构维度查询，当前个人（self）权限禁止访问。",
                                    retryable=False,
                                    blocked_tables=[src.norm_table],
                                )

                if table_preds:
                    if src.is_left_join_right and src.join_node is not None:
                        join_on_preds.append((src.join_node, table_preds))
                    else:
                        where_preds.extend(table_preds)

            # 5. 检查当前作用域所有嵌套子查询（WHERE/HAVING/ON/SELECT 中的 EXISTS/IN/标量子查询）
            child_outer_scopes = (source_taint_map,) + outer_scopes
            for clause_key in ("where", "group", "having", "order", "qualify"):
                clause_node = node.args.get(clause_key)
                for nested_q in _find_nested_queries_in_expr(clause_node):
                    _sub_cols, err_nested = await _process_query(nested_q, local_ctes, child_outer_scopes)
                    if err_nested is not None:
                        return None, err_nested
            for join in node.args.get("joins") or []:
                if isinstance(join, exp.Join):
                    for nested_q in _find_nested_queries_in_expr(join.args.get("on")):
                        _sub_cols, err_nested = await _process_query(nested_q, local_ctes, child_outer_scopes)
                        if err_nested is not None:
                            return None, err_nested
            for proj in node.expressions:
                for nested_q in _find_nested_queries_in_expr(proj):
                    _sub_cols, err_nested = await _process_query(nested_q, local_ctes, child_outer_scopes)
                    if err_nested is not None:
                        return None, err_nested

            # 6. 第 4 层列级白名单与污点判定（必须在注入 WHERE 之前检查，以免把注入列或已检查表达式混淆）
            def _is_col_tainted(col_node: exp.Column) -> bool:
                db_ref = (col_node.db or "").strip('`" ').lower()
                tbl_ref = (col_node.table or "").strip('`" ').lower()
                col_name = (col_node.name or "").strip('`" ').lower()
                if not col_name:
                    return False
                lookup_key = f"{db_ref}.{tbl_ref}" if db_ref and tbl_ref else tbl_ref
                if lookup_key:
                    if lookup_key in source_taint_map:
                        return bool(source_taint_map[lookup_key].get(col_name, False))
                    for scope in outer_scopes:
                        if lookup_key in scope:
                            return bool(scope[lookup_key].get(col_name, False))
                    return False
                if any(tmap.get(col_name, False) for tmap in source_taint_map.values()):
                    return True
                return any(tmap.get(col_name, False) for scope in outer_scopes for tmap in scope.values())

            # 6a. WHERE / ON / GROUP BY / HAVING / ORDER BY / QUALIFY 禁止引用受限列
            for clause_key in ("where", "group", "having", "order", "qualify"):
                clause_node = node.args.get(clause_key)
                for subnode in _iter_expr_nodes_in_scope(clause_node):
                    if isinstance(subnode, exp.Column) and _is_col_tainted(subnode):
                        return None, self._deny(
                            hit_scope,
                            f"禁止在条件、分组或排序子句中引用受保护的明文姓名列 '{subnode.name}'，防止侧信道推断。",
                            retryable=True,
                        )
            for join in node.args.get("joins") or []:
                if isinstance(join, exp.Join):
                    for subnode in _iter_expr_nodes_in_scope(join.args.get("on")):
                        if isinstance(subnode, exp.Column) and _is_col_tainted(subnode):
                            return None, self._deny(
                                hit_scope,
                                f"禁止在 JOIN ON 条件中引用受保护的明文姓名列 '{subnode.name}'。",
                                retryable=True,
                            )

            # 6b. SELECT 投影白名单（仅允许裸 Column 或 Column AS Alias）
            out_cols: list[tuple[str, bool]] = []
            for proj in node.expressions:
                if isinstance(proj, exp.Column):
                    tainted = _is_col_tainted(proj)
                    out_cols.append((proj.name.strip('`" '), tainted))
                    continue
                if isinstance(proj, exp.Alias) and isinstance(proj.this, exp.Column):
                    tainted = _is_col_tainted(proj.this)
                    out_cols.append((proj.alias.strip('`" '), tainted))
                    continue
                # 其他复杂表达式内绝不允许出现受限列
                for subnode in _iter_expr_nodes_in_scope(proj):
                    if isinstance(subnode, exp.Column) and _is_col_tainted(subnode):
                        return None, self._deny(
                            hit_scope,
                            f"受保护的明文姓名列 '{subnode.name}' 仅支持直接查询或 AS 别名，禁止使用函数、类型转换、拼接或聚合包裹。",
                            retryable=True,
                        )
                out_name = ""
                if isinstance(proj, exp.Alias):
                    out_name = proj.alias.strip('`" ')
                elif hasattr(proj, "alias_or_name"):
                    out_name = str(proj.alias_or_name or "").strip('`" ')
                out_cols.append((out_name, False))

            # 6c. 禁止 GROUP BY / HAVING / ORDER BY / QUALIFY 引用受限 SELECT 别名，及 GROUP BY / ORDER BY 位置序号
            tainted_aliases = {cname.lower() for cname, is_tainted in out_cols if is_tainted and cname}
            if tainted_aliases:
                for clause_key in ("group", "having", "order", "qualify"):
                    clause_node = node.args.get(clause_key)
                    for subnode in _iter_expr_nodes_in_scope(clause_node):
                        if isinstance(subnode, exp.Column):
                            sub_tbl = (subnode.table or "").strip('`" ').lower()
                            sub_col = (subnode.name or "").strip('`" ').lower()
                            if not sub_tbl and sub_col in tainted_aliases:
                                return None, self._deny(
                                    hit_scope,
                                    f"禁止在分组、过滤或排序子句中通过别名 '{subnode.name}' 引用受保护的明文姓名列，防止侧信道推断。",
                                    retryable=True,
                                )

            order_node = node.args.get("order")
            if isinstance(order_node, exp.Order):
                for ordered in order_node.expressions:
                    pos_target = ordered.this if isinstance(ordered, exp.Ordered) else ordered
                    idx = _extract_positional_index(pos_target)
                    if 0 <= idx < len(out_cols) and out_cols[idx][1]:
                        return None, self._deny(
                            hit_scope,
                            "禁止按受保护的明文姓名列位置序号排序。",
                            retryable=True,
                        )

            group_node = node.args.get("group")
            if isinstance(group_node, exp.Group):
                for g_expr in group_node.expressions:
                    idx = _extract_positional_index(g_expr)
                    if 0 <= idx < len(out_cols) and out_cols[idx][1]:
                        return None, self._deny(
                            hit_scope,
                            "禁止按受保护的明文姓名列位置序号分组。",
                            retryable=True,
                        )

            # 7. 执行 WHERE / LEFT JOIN ON 括号合取注入
            for join_node, on_preds in join_on_preds:
                orig_on = join_node.args.get("on")
                if orig_on is not None:
                    join_node.set("on", _and_combine([exp.Paren(this=orig_on)] + on_preds))
                else:
                    join_node.set("on", _and_combine(on_preds))

            if where_preds:
                orig_where = node.args.get("where")
                if isinstance(orig_where, exp.Where) and orig_where.this is not None:
                    node.set("where", exp.Where(this=_and_combine([exp.Paren(this=orig_where.this)] + where_preds)))
                else:
                    node.set("where", exp.Where(this=_and_combine(where_preds)))

            return out_cols, None

        root_cols, err_res = await _process_query(root, {})
        if err_res is not None:
            return err_res

        force_mask_cols: list[str] = []
        seen_mask: set[str] = set()
        for cname, tainted in root_cols or ():
            if tainted and cname:
                lowered = cname.lower()
                if lowered not in seen_mask:
                    seen_mask.add(lowered)
                    force_mask_cols.append(cname)

        rewritten = root.sql(dialect=_DIALECT)
        return SqlGuardResult(
            ok=True,
            hit_scope=hit_scope,
            tables_hit=tuple(tables_hit),
            rewritten_sql=rewritten,
            force_person_mask_columns=tuple(force_mask_cols),
        )

    @staticmethod
    def _deny(
        hit_scope: str,
        message: str,
        *,
        retryable: bool,
        blocked_tables: list[str] | tuple[str, ...] = (),
    ) -> SqlGuardResult:
        return SqlGuardResult(
            ok=False,
            hit_scope=hit_scope,
            tables_hit=tuple(blocked_tables),
            denial_reason=message,
            refusal=_refusal(message=message, retryable=retryable, blocked_tables=blocked_tables),
        )
