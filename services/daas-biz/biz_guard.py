# -*- coding: utf-8 -*-
"""daas-biz 统一守卫门面，对接 daas-query/engine.py 的 biz_guard 钩子。"""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from biz_policy import BizPolicyManager, _normalize_table_name
from org_tree import OrgTreeManager
from sql_guard import BizSqlGuard, SqlGuardResult


class BizGuard:
    """聚合表权限、机构树、SQL AST 守卫与字段提示的统一门面。"""

    def __init__(self) -> None:
        self.policy_mgr = BizPolicyManager()
        self.org_tree_mgr = OrgTreeManager()
        self.sql_guard = BizSqlGuard(self.policy_mgr, self.org_tree_mgr)

    def reset_caches(self) -> None:
        self.policy_mgr.clear_snapshots()
        self.org_tree_mgr.clear_cache()

    def ensure_loaded_or_error(self) -> str | None:
        return self.policy_mgr.ensure_loaded_or_error()

    def resolve_user_scope(self, user_ctx: Any) -> str:
        return self.policy_mgr.resolve_user_scope(user_ctx)

    def is_datasource_allowed(self, datasource: str, user_ctx: Any) -> bool:
        return self.policy_mgr.is_datasource_allowed(datasource, user_ctx)

    def is_table_allowed(self, table_name: str, user_ctx: Any) -> bool:
        return self.policy_mgr.is_table_allowed(table_name, user_ctx)

    def make_table_checker(self, user_ctx: Any) -> Callable[[str], bool]:
        return self.policy_mgr.make_table_checker(user_ctx)

    def list_authorized_tables(
        self,
        user_ctx: Any,
        *,
        datasource: str,
        schema: str | None = None,
        keyword: str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        return self.policy_mgr.list_authorized_tables(
            user_ctx,
            datasource=datasource,
            schema=schema,
            keyword=keyword,
            limit=limit,
        )

    def build_describe_hint(self, table_name: str, user_ctx: Any) -> dict[str, Any]:
        norm = _normalize_table_name(table_name)
        scope = self.policy_mgr.resolve_user_scope(user_ctx)
        rpol = self.policy_mgr.row_policy.tables.get(norm)
        auto_filters: list[str] = []
        if rpol:
            if rpol.tenant_col and rpol.tenant_val:
                auto_filters.append(f"{rpol.tenant_col}='{rpol.tenant_val}'")
            if scope == "org" and rpol.org_col:
                auto_filters.append(f"{rpol.org_col} IN (<本支行及下辖机构子树>)")
            elif scope == "self" and rpol.work_col:
                auto_filters.append(f"{rpol.work_col}='<当前员工工号>'")
        mask_cols = list(rpol.mask_cols) if rpol else []
        return {
            "scope": scope,
            "auto_injected_filters": auto_filters,
            "no_select_star": True,
            "forbidden_filter_or_func_columns": mask_cols,
            "guidance": (
                "行级范围（机构子树/工号/租户）由服务端自动注入，查全辖汇总时请勿手工限定单个机构号"
                "（除非用户明确点名查某个具体网点）；严禁使用 SELECT *；禁止对受保护明文姓名列执行筛选、排序或函数处理。"
            ),
        }

    async def validate_and_rewrite_sql(
        self,
        sql: str,
        *,
        datasource: str,
        user_ctx: Any,
        call_sp_manager: Callable[[str, str, int], Awaitable[dict[str, Any]]],
    ) -> SqlGuardResult:
        return await self.sql_guard.validate_and_rewrite_sql(
            sql,
            datasource=datasource,
            user_ctx=user_ctx,
            call_sp_manager=call_sp_manager,
        )
