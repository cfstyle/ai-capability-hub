# -*- coding: utf-8 -*-
"""daas-biz 内部只读管理扩展路由（供 ACH admin-ext 透传，严禁注册为 MCP tool）。"""

from __future__ import annotations

import hmac
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse

from acl_store import (
    list_acl_backups,
    rollback_acl_backup,
    save_acl_payload,
    validate_acl_payload,
)


def _verify_internal_secret(request: Request) -> JSONResponse | None:
    expected = os.getenv("HUB_INTERNAL_SERVICE_SECRET", "").strip()
    if not expected:
        return None
    provided = str(request.headers.get("X-Internal-Secret") or "").strip()
    if not provided or not hmac.compare_digest(provided, expected):
        return JSONResponse(status_code=403, content={"detail": "Invalid internal service secret"})
    return None


def _file_meta(path: Path) -> tuple[str, float | None]:
    try:
        st = path.stat()
        return str(path), st.st_mtime
    except OSError:
        return str(path), None


def _serialize_business_acl(acl: Any) -> dict[str, Any]:
    def _scope_dict(rule: Any) -> dict[str, Any]:
        return {
            "users": sorted(rule.users),
            "dept_codes": sorted(rule.dept_codes),
            "role_keywords": list(rule.role_keywords),
            "exclude_role_keywords": list(rule.exclude_role_keywords),
        }

    return {
        "self_fallback_to_org_when_no_work_col": bool(acl.self_fallback_to_org_when_no_work_col),
        "allowed_datasources": sorted(acl.allowed_datasources),
        "scope_rules": {
            "bank": _scope_dict(acl.bank_rule),
            "org": _scope_dict(acl.org_rule),
            "self": _scope_dict(acl.self_rule),
        },
        "table_groups": {
            name: [m.raw for m in matchers]
            for name, matchers in acl.table_groups.items()
        },
        "table_grants": [
            {
                "groups": list(g.groups),
                "tables": [m.raw for m in g.matchers],
                "users": sorted(g.users),
                "dept_codes": sorted(g.dept_codes),
                "role_keywords": list(g.role_keywords),
                "min_seclevel": int(g.min_seclevel),
            }
            for g in acl.table_grants
        ],
        "default_public_tables": [m.raw for m in acl.default_public_matchers],
    }


def _serialize_row_policy(rpol: Any) -> dict[str, Any]:
    tables = [
        {
            "table_name": t.table_name,
            "level": t.level,
            "org_col": t.org_col,
            "work_col": t.work_col,
            "tenant_col": t.tenant_col,
            "tenant_val": t.tenant_val,
            "mask_cols": list(t.mask_cols),
        }
        for t in sorted(rpol.tables.values(), key=lambda x: x.table_name)
    ]
    return {
        "org_tree_table": rpol.org_tree_table,
        "org_tree_id_col": rpol.org_tree_id_col,
        "org_tree_parent_col": rpol.org_tree_parent_col,
        "org_tree_ttl_seconds": int(rpol.org_tree_ttl_seconds),
        "table_count": len(tables),
        "tables": tables,
    }


def register_admin_routes(mcp: Any, biz_guard: Any) -> None:
    """向 FastMCP 实例挂载 /internal/admin/* 只读管理路由（对 tools/list 不可见）。"""
    from engine import _extract_user_context_header

    @mcp.custom_route("/internal/admin/rules", methods=["GET"])
    async def internal_admin_rules(request: Request) -> JSONResponse:
        denied = _verify_internal_secret(request)
        if denied is not None:
            return denied

        err = biz_guard.ensure_loaded_or_error()
        acl_path, acl_mtime = _file_meta(biz_guard.policy_mgr._acl_path())
        row_policy_path, row_policy_mtime = _file_meta(biz_guard.policy_mgr._row_policy_path())

        business_acl_data = None
        row_policy_data = None
        if err is None:
            business_acl_data = _serialize_business_acl(biz_guard.policy_mgr.acl)
            row_policy_data = _serialize_row_policy(biz_guard.policy_mgr.row_policy)

        return JSONResponse(
            status_code=200,
            content={
                "loaded": err is None,
                "error": err,
                "acl_path": acl_path,
                "acl_mtime": acl_mtime,
                "row_policy_path": row_policy_path,
                "row_policy_mtime": row_policy_mtime,
                "business_acl": business_acl_data,
                "row_policy": row_policy_data,
            },
        )

    @mcp.custom_route("/internal/admin/dry-run", methods=["POST"])
    async def internal_admin_dry_run(request: Request) -> JSONResponse:
        denied = _verify_internal_secret(request)
        if denied is not None:
            return denied

        body: dict[str, Any] = {}
        try:
            raw = await request.body()
            if raw:
                parsed = json.loads(raw.decode("utf-8"))
                if isinstance(parsed, dict):
                    body = parsed
        except Exception:
            return JSONResponse(status_code=400, content={"detail": "Invalid JSON body"})

        err = biz_guard.ensure_loaded_or_error()
        if err is not None:
            return JSONResponse(
                status_code=200,
                content={
                    "ok": False,
                    "error": err,
                    "scope": "none",
                    "authorized_tables": {"total": 0, "items": []},
                    "sql_result": None,
                },
            )

        ctx_adapter = SimpleNamespace(request_context=SimpleNamespace(request=request))
        user_ctx = _extract_user_context_header(ctx_adapter)
        if (
            user_ctx is None
            or not user_ctx.user_id
            or user_ctx.user_id.lower() in {"guest", "unknown"}
        ):
            return JSONResponse(
                status_code=200,
                content={
                    "ok": False,
                    "error": "缺少有效的员工组织画像（X-Hub-User-Context），线上调用将被 Fail-Closed 拦截",
                    "scope": "none",
                    "user": None,
                    "authorized_tables": {"total": 0, "items": []},
                    "sql_result": None,
                },
            )

        if user_ctx.is_active is not True:
            return JSONResponse(
                status_code=200,
                content={
                    "ok": False,
                    "error": f"员工 '{user_ctx.user_id}' 状态为非在职/已停用，线上调用将被拦截",
                    "scope": "none",
                    "user": {
                        "user_id": user_ctx.user_id,
                        "name": user_ctx.name,
                        "dept_code": user_ctx.dept_code,
                        "dept_name": user_ctx.dept_name,
                        "role": user_ctx.role,
                        "seclevel": user_ctx.seclevel,
                        "is_active": user_ctx.is_active,
                    },
                    "authorized_tables": {"total": 0, "items": []},
                    "sql_result": None,
                },
            )

        acl_ds = sorted(biz_guard.policy_mgr.acl.allowed_datasources)
        req_ds = str(body.get("datasource") or "").strip()
        datasource = req_ds or (acl_ds[0] if acl_ds else "daas")
        schema = str(body.get("schema") or "").strip() or None
        keyword = str(body.get("keyword") or "").strip() or None
        sql = str(body.get("sql") or "").strip()

        scope = biz_guard.resolve_user_scope(user_ctx)
        ds_allowed = biz_guard.is_datasource_allowed(datasource, user_ctx)
        auth_tables = biz_guard.list_authorized_tables(
            user_ctx,
            datasource=datasource,
            schema=schema,
            keyword=keyword,
            limit=200,
        )

        sql_result = None
        if sql:
            if not ds_allowed:
                sql_result = {
                    "ok": False,
                    "hit_scope": scope,
                    "tables_hit": [],
                    "rewritten_sql": "",
                    "force_person_mask_columns": [],
                    "denial_reason": f"数据源 '{datasource}' 不在允许范围内",
                    "refusal": None,
                }
            else:
                async def _no_exec_org_tree(_ds: str, _sql: str, _limit: int) -> dict[str, Any]:
                    raise RuntimeError(
                        "当前试跑未连接实时机构树数据源（db2admin.ss_dept），请先在管理端确认机构树缓存或仅做静态 AST 校验"
                    )

                res = await biz_guard.validate_and_rewrite_sql(
                    sql,
                    datasource=datasource,
                    user_ctx=user_ctx,
                    call_sp_manager=_no_exec_org_tree,
                )
                sql_result = {
                    "ok": res.ok,
                    "hit_scope": res.hit_scope,
                    "tables_hit": list(res.tables_hit),
                    "rewritten_sql": res.rewritten_sql,
                    "force_person_mask_columns": list(res.force_person_mask_columns),
                    "denial_reason": res.denial_reason,
                    "refusal": res.refusal,
                }

        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "scope": scope,
                "datasource": datasource,
                "datasource_allowed": ds_allowed,
                "user": {
                    "user_id": user_ctx.user_id,
                    "name": user_ctx.name,
                    "dept_code": user_ctx.dept_code,
                    "dept_name": user_ctx.dept_name,
                    "role": user_ctx.role,
                    "seclevel": user_ctx.seclevel,
                    "is_active": user_ctx.is_active,
                },
                "authorized_tables": auth_tables,
                "sql_result": sql_result,
            },
        )

    async def _read_json_object(request: Request) -> tuple[dict[str, Any] | None, JSONResponse | None]:
        raw = await request.body()
        if not raw:
            return {}, None
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception:
            return None, JSONResponse(status_code=400, content={"detail": "Invalid JSON body"})
        if not isinstance(parsed, dict):
            return None, JSONResponse(status_code=400, content={"detail": "JSON body must be an object"})
        return parsed, None

    def _reload_biz_guard() -> str | None:
        biz_guard.policy_mgr.clear_snapshots()
        return biz_guard.ensure_loaded_or_error()

    @mcp.custom_route("/internal/admin/rules/acl/validate", methods=["POST"])
    async def internal_admin_validate_acl(request: Request) -> JSONResponse:
        denied = _verify_internal_secret(request)
        if denied is not None:
            return denied

        body, parse_err = await _read_json_object(request)
        if parse_err is not None or body is None:
            return parse_err or JSONResponse(status_code=400, content={"detail": "Invalid JSON body"})

        if "business_acl" not in body:
            return JSONResponse(status_code=400, content={"detail": "Missing business_acl field"})

        acl_path = biz_guard.policy_mgr._acl_path()
        result = validate_acl_payload(body["business_acl"], acl_path)
        return JSONResponse(status_code=200, content=result)

    @mcp.custom_route("/internal/admin/rules/acl", methods=["POST"])
    async def internal_admin_save_acl(request: Request) -> JSONResponse:
        denied = _verify_internal_secret(request)
        if denied is not None:
            return denied

        body, parse_err = await _read_json_object(request)
        if parse_err is not None or body is None:
            return parse_err or JSONResponse(status_code=400, content={"detail": "Invalid JSON body"})

        if "business_acl" not in body:
            return JSONResponse(status_code=400, content={"detail": "Missing business_acl field"})

        operator = str(request.headers.get("X-Admin-Operator") or "admin").strip() or "admin"
        comment = str(body.get("comment") or "").strip()
        acl_path = biz_guard.policy_mgr._acl_path()
        try:
            saved = save_acl_payload(
                body["business_acl"],
                acl_path,
                operator=operator,
                comment=comment,
            )
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"detail": str(exc)})

        reload_err = _reload_biz_guard()
        if reload_err is not None:
            return JSONResponse(status_code=500, content={"detail": f"写入后热重载失败: {reload_err}"})
        return JSONResponse(status_code=200, content=saved)

    @mcp.custom_route("/internal/admin/rules/backups", methods=["GET"])
    async def internal_admin_list_backups(request: Request) -> JSONResponse:
        denied = _verify_internal_secret(request)
        if denied is not None:
            return denied

        acl_path = biz_guard.policy_mgr._acl_path()
        return JSONResponse(status_code=200, content={"backups": list_acl_backups(acl_path)})

    @mcp.custom_route("/internal/admin/rules/rollback", methods=["POST"])
    async def internal_admin_rollback_acl(request: Request) -> JSONResponse:
        denied = _verify_internal_secret(request)
        if denied is not None:
            return denied

        body, parse_err = await _read_json_object(request)
        if parse_err is not None or body is None:
            return parse_err or JSONResponse(status_code=400, content={"detail": "Invalid JSON body"})

        backup_id = str(body.get("backup_id") or "").strip()
        comment = str(body.get("comment") or "").strip()
        operator = str(request.headers.get("X-Admin-Operator") or "admin").strip() or "admin"
        acl_path = biz_guard.policy_mgr._acl_path()
        try:
            res = rollback_acl_backup(
                backup_id,
                acl_path,
                operator=operator,
                comment=comment,
            )
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"detail": str(exc)})
        except FileNotFoundError as exc:
            return JSONResponse(status_code=404, content={"detail": str(exc)})

        reload_err = _reload_biz_guard()
        if reload_err is not None:
            return JSONResponse(status_code=500, content={"detail": f"回滚后热重载失败: {reload_err}"})
        return JSONResponse(status_code=200, content=res)
