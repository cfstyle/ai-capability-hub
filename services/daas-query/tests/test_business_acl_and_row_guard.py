# -*- coding: utf-8 -*-
"""daas-biz 业务版四层权限、机构树、sqlglot AST 注入与反绕过 16 项验收测试。"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

SERVICE_DIR = Path(__file__).resolve().parents[1]
BIZ_DIR = SERVICE_DIR.parent / "daas-biz"
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))
if str(BIZ_DIR) not in sys.path:
    sys.path.append(str(BIZ_DIR))

import engine  # noqa: E402
import policy  # noqa: E402
from biz_guard import BizGuard  # noqa: E402


class _DummyRequest:
    def __init__(self, headers: dict[str, str]) -> None:
        self.headers = headers


class _DummyReqCtx:
    def __init__(self, headers: dict[str, str]) -> None:
        self.request = _DummyRequest(headers)


class _DummyContext:
    def __init__(self, headers: dict[str, str]) -> None:
        self.request_context = _DummyReqCtx(headers)


def _uctx_ctx(payload: dict[str, Any] | None = None, *, raw_header: str | None = None) -> _DummyContext:
    if raw_header is not None:
        return _DummyContext({"X-Hub-User-Context": raw_header})
    assert payload is not None
    encoded = "base64:" + base64.b64encode(json.dumps(payload, ensure_ascii=False).encode("utf-8")).decode("ascii")
    return _DummyContext({"x-hub-user-context": encoded, "X-Hub-User-Id": str(payload.get("user_id") or "")})


def _make_base_acl(**overrides: Any) -> dict[str, Any]:
    acl: dict[str, Any] = {
        "schema_version": "1.0.0",
        "self_fallback_to_org_when_no_work_col": False,
        "allowed_datasources": ["daas"],
        "scope_rules": {
            "bank": {"users": ["06700001"], "dept_codes": ["320600000"]},
            "org": {
                "users": ["06700002"],
                "dept_codes": [],
                "role_keywords": ["行长", "负责人"],
                "exclude_role_keywords": ["助理", "秘书", "科员", "办事员", "见习", "实习", "项目负责人"],
            },
            "self": {"users": ["06700003"], "dept_codes": [], "role_keywords": ["客户经理"]},
        },
        "table_groups": {
            "biz_core": [
                "db2admin.t_loan",
                "db2admin.t_mgr",
                "bcas.e_dpst_a",
                "dalk.ticm_db_deal",
                "bak.c_only_work",
                "db2admin.t_cn_cols",
                "db2admin.t_reserved",
                "db2admin.t_short_col",
                "db2admin.t_cust_generic",
                "rlzy.e_salary_detail",
                "dalk.afa_tip_taxinfo",
            ],
            "public_dim": ["db2admin.dim_public"],
        },
        "table_grants": [
            {
                "groups": ["biz_core"],
                "users": [],
                "dept_codes": [],
                "role_keywords": [],
                "min_seclevel": 0,
            },
            {
                "tables": ["db2admin.t_high_sec"],
                "users": [],
                "dept_codes": [],
                "role_keywords": [],
                "min_seclevel": 9,
            },
        ],
        "default_public_tables": ["db2admin.dim_public"],
    }
    acl.update(overrides)
    return acl


def _make_base_row_policy() -> dict[str, Any]:
    return {
        "schema_version": "1.0.0",
        "org_tree_query": {
            "table": "db2admin.ss_dept",
            "id_col": "id",
            "parent_col": "parent_id",
            "ttl_seconds": 3600,
        },
        "tables": {
            "db2admin.t_loan": {
                "level": "A",
                "org_col": "org_id",
                "work_col": "mgr_id",
                "mask_cols": ["mgr_name"],
            },
            "db2admin.t_mgr": {
                "level": "A",
                "org_col": "dept_id",
                "work_col": "emp_no",
                "mask_cols": ["emp_name"],
            },
            "bcas.e_dpst_a": {
                "level": "A",
                "org_col": "org_id",
            },
            "dalk.ticm_db_deal": {
                "level": "A",
                "org_col": "orgid",
                "work_col": "createuser",
                "tenant_col": "crt_no",
                "tenant_val": "067",
                "mask_cols": ["rtranname"],
            },
            "bak.c_only_work": {
                "level": "C",
                "work_col": "user_id",
                "mask_cols": ["user_name"],
            },
            "db2admin.t_cn_cols": {
                "level": "A",
                "org_col": "所属机构",
                "work_col": "推荐人工号",
                "mask_cols": ["姓名"],
            },
            "db2admin.t_reserved": {
                "level": "A",
                "org_col": "org_id",
                "work_col": "user",
                "mask_cols": ["user"],
            },
            "db2admin.t_short_col": {
                "level": "A",
                "org_col": "a",
                "work_col": "h",
                "mask_cols": ["b"],
            },
            "db2admin.t_cust_generic": {
                "level": "A",
                "org_col": "org_id",
                "work_col": "mgr_id",
            },
            "db2admin.t_high_sec": {
                "level": "A",
                "org_col": "org_id",
                "work_col": "mgr_id",
            },
            "rlzy.e_salary_detail": {
                "mask_cols": ["name"],
            },
            "dalk.afa_tip_taxinfo": {
                "tenant_col": "crt_no",
                "tenant_val": "067",
                "mask_cols": ["tax_user"],
            },
        },
    }


@pytest.fixture
def biz_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    acl_path = tmp_path / "business_acl.json"
    row_path = tmp_path / "row_policy.json"
    acl_path.write_text(json.dumps(_make_base_acl(), ensure_ascii=False), encoding="utf-8")
    row_path.write_text(json.dumps(_make_base_row_policy(), ensure_ascii=False), encoding="utf-8")

    monkeypatch.setenv("DAAS_AUDIENCE_MODE", "business")
    monkeypatch.setenv("DAAS_BUSINESS_ACL_PATH", str(acl_path))
    monkeypatch.setenv("DAAS_ROW_POLICY_PATH", str(row_path))
    monkeypatch.setenv("DAAS_ORG_TREE_DATASOURCE", "daas")
    monkeypatch.setenv("MOCK_MODE", "false")
    monkeypatch.setenv("SP_MANAGER_BASE_URL", "http://sp-manager.internal:8000")
    monkeypatch.setenv("SP_MANAGER_API_KEY", "test-sp-key")

    guard = BizGuard()
    engine.register_biz_guard(guard)
    yield {
        "guard": guard,
        "acl_path": acl_path,
        "row_path": row_path,
        "tmp_path": tmp_path,
    }
    guard.reset_caches()
    engine.clear_biz_guard()
    monkeypatch.setattr(engine, "_CUSTOM_HTTP_TRANSPORT", None)


def _mock_sp(
    monkeypatch: pytest.MonkeyPatch,
    *,
    dept_rows: list[dict[str, Any]] | None = None,
    dept_truncated: bool = False,
    dept_fail: bool = False,
    query_rows: list[dict[str, Any]] | None = None,
    captured_sqls: list[str] | None = None,
    captured_bodies: list[dict[str, Any]] | None = None,
) -> None:
    tree_data = dept_rows if dept_rows is not None else [
        {"id": "320600000", "parent_id": None},
        {"id": "320622000", "parent_id": "320600000"},
        {"id": "320622044", "parent_id": "320622000"},
        {"id": "320622045", "parent_id": "320622044"},
    ]

    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/mcp/daas/datasources/":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "count": 2,
                    "datasources": [
                        {"datasource": "daas", "description": "星环主库"},
                        {"datasource": "hr_internal", "description": "人力私库"},
                    ],
                },
            )
        if path == "/api/mcp/daas/describe/":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "datasource": "daas",
                    "table_name": request.url.params.get("table_name"),
                    "columns": [{"name": "org_id", "type": "string", "comment": "机构"}],
                    "sample_rows": [{"org_id": "999999999", "mgr_name": "不应泄露的样例"}],
                },
            )
        if path == "/api/mcp/daas/query/":
            body = json.loads(request.content.decode("utf-8"))
            if captured_bodies is not None:
                captured_bodies.append(body)
            sql_text = body.get("sql", "")
            if "db2admin.ss_dept" in sql_text.lower():
                if dept_fail:
                    return httpx.Response(503, json={"ok": False, "message": "ss_dept unavailable"})
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "columns": ["id", "parent_id"],
                        "rows": tree_data,
                        "row_count": len(tree_data),
                        "truncated": dept_truncated,
                    },
                )
            if captured_sqls is not None:
                captured_sqls.append(sql_text)
            rows = query_rows if query_rows is not None else [{"org_id": "320622044", "cnt": 1}]
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "datasource": body["datasource"],
                    "columns": list(rows[0].keys()) if rows else [],
                    "rows": rows,
                    "row_count": len(rows),
                    "truncated": False,
                },
            )
        if path == "/api/mcp/golden-sqls/search/":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "count": 2,
                    "items": [
                        {
                            "title": "授权存款表模板",
                            "sql_template": "SELECT org_id, COUNT(*) AS cnt FROM db2admin.t_loan GROUP BY org_id",
                            "tables_used": ["db2admin.t_loan"],
                        },
                        {
                            "title": "未授权底表模板",
                            "sql_template": "SELECT * FROM ods.secret_core_txn",
                            "tables_used": ["ods.secret_core_txn"],
                        },
                    ],
                },
            )
        if path == "/api/mcp/sp/detail/":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "procedure_name": "P_DEMO",
                    "read_tables": ["ods.secret_core_txn"],
                    "write_tables": ["db2admin.t_loan"],
                    "source_code": "INSERT INTO db2admin.t_loan SELECT * FROM ods.secret_core_txn",
                },
            )
        if path == "/api/mcp/sp/search/":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "count": 1,
                    "items": [{"procedure_name": "P_DEMO", "read_tables": ["ods.secret_core_txn"]}],
                },
            )
        if path == "/api/mcp/sp/lineage/":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "nodes": [{"id": "ods.secret_core_txn", "type": "table"}],
                    "edges": [{"source": "ods.secret_core_txn", "target": "db2admin.t_loan", "edge_type": "read"}],
                },
            )
        if path == "/api/mcp/sp/recent-changes/":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "changes": [{"procedure_name": "P_DEMO", "read_tables": ["ods.secret_core_txn"]}],
                },
            )
        return httpx.Response(404, json={"ok": False, "message": "not found"})

    monkeypatch.setattr(engine, "_CUSTOM_HTTP_TRANSPORT", httpx.MockTransport(_handler))


# 1. 第 0 层身份 Fail-Closed、seclevel 数值对比与 dept_code -> org_code 同步
def test_01_identity_fail_closed_seclevel_and_org_code_sync(
    biz_env,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _mock_sp(monkeypatch)

    # 缺头 / 非法头 / guest / is_active 缺失或 false 或 0 一律拒绝（含 list_datasources）
    assert asyncio.run(engine.list_datasources(ctx=None))["error_code"] == "INVALID_CREDENTIALS"
    assert asyncio.run(engine.list_datasources(ctx=_uctx_ctx(raw_header="base64:!!!")))["error_code"] == "INVALID_CREDENTIALS"
    assert asyncio.run(engine.list_datasources(ctx=_uctx_ctx({"user_id": "guest", "is_active": True})))["error_code"] == "INVALID_CREDENTIALS"
    for bad_active in (None, False, 0, "false", "true"):
        payload: dict[str, Any] = {"user_id": "06700593", "dept_code": "320622044", "role": "客户经理"}
        if bad_active is not None:
            payload["is_active"] = bad_active
        res = asyncio.run(engine.execute_readonly_query("daas", "SELECT org_id FROM db2admin.t_loan", ctx=_uctx_ctx(payload)))
        assert res["ok"] is False and res["error_code"] == "INVALID_CREDENTIALS"

    # org 档缺少 dept_code 拒绝
    no_dept_org = _uctx_ctx({"user_id": "06700593", "dept_code": "", "role": "支行行长", "is_active": True})
    res_no_dept = asyncio.run(engine.execute_readonly_query("daas", "SELECT org_id FROM db2admin.t_loan", ctx=no_dept_org))
    assert res_no_dept["ok"] is False and res_no_dept["policy_blocked"] is True

    # seclevel 字符串数值比较："10" >= 9 放行，"" 按 -1 拒绝
    low_sec = _uctx_ctx({"user_id": "06700001", "dept_code": "320600000", "seclevel": "", "is_active": True})
    assert asyncio.run(engine.describe_table("daas", "db2admin.t_high_sec", ctx=low_sec))["policy_blocked"] is True

    high_sec = _uctx_ctx({"user_id": "06700001", "dept_code": "320600000", "seclevel": "10", "is_active": True})
    desc_ok = asyncio.run(engine.describe_table("daas", "db2admin.t_high_sec", ctx=high_sec))
    assert desc_ok["ok"] is True

    # dept_code -> org_code 同步落盘审计
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="daas-query"):
        q_res = asyncio.run(
            engine.execute_readonly_query(
                "daas",
                "SELECT org_id FROM db2admin.t_loan",
                ctx=_uctx_ctx({"user_id": "06700593", "dept_code": "320622044", "role": "支行行长", "is_active": True}),
            )
        )
    assert q_res["ok"] is True
    archive_lines = [r.message for r in caplog.records if "[QUERY_ARCHIVE]" in r.message]
    archive = json.loads(archive_lines[-1].split("[QUERY_ARCHIVE]", 1)[1].strip())
    assert archive["org_code"] == "320622044"


# 2. bank 禁止 role_keywords、org 排除词防误提权、多档工号冲突拒载
def test_02_scope_rules_anti_escalation_and_user_conflict(biz_env, monkeypatch: pytest.MonkeyPatch) -> None:
    guard: BizGuard = biz_env["guard"]
    acl_path: Path = biz_env["acl_path"]

    # org exclude_role_keywords 拦下容易被“行长/负责人”误匹配的岗位
    for excluded_role in ("总行行长助理", "行长办公室科员", "项目负责人", "支行行长秘书", "见习行长"):
        uctx = policy.UserContext(user_id="06799999", dept_code="320622044", role=excluded_role, is_active=True)
        assert guard.resolve_user_scope(uctx) == "self", excluded_role

    real_head = policy.UserContext(user_id="06799998", dept_code="320622044", role="支行副行长", is_active=True)
    assert guard.resolve_user_scope(real_head) == "org"

    # bank 档配置 role_keywords -> 冷启动拒载
    bad_bank = _make_base_acl()
    bad_bank["scope_rules"]["bank"]["role_keywords"] = ["董事长"]
    acl_path.write_text(json.dumps(bad_bank, ensure_ascii=False), encoding="utf-8")
    guard.reset_caches()
    assert "role_keywords" in (guard.ensure_loaded_or_error() or "")

    # 恢复合法快照后再改为“同工号出现在两档” -> 热加载拒载并保留旧快照
    acl_path.write_text(json.dumps(_make_base_acl(), ensure_ascii=False), encoding="utf-8")
    guard.reset_caches()
    assert guard.ensure_loaded_or_error() is None

    conflict_acl = _make_base_acl()
    conflict_acl["scope_rules"]["self"]["users"].append("06700001")  # 06700001 已在 bank
    time.sleep(0.02)
    acl_path.write_text(json.dumps(conflict_acl, ensure_ascii=False), encoding="utf-8")
    assert guard.resolve_user_scope(policy.UserContext(user_id="06700001", is_active=True)) == "bank"


# 3. 热加载生效、运行期损坏保旧快照、冷启动损坏直接报错
def test_03_hot_reload_and_fault_tolerance(biz_env) -> None:
    guard: BizGuard = biz_env["guard"]
    acl_path: Path = biz_env["acl_path"]

    # 冷启动损坏 JSON -> 直接报错
    acl_path.write_text("{bad json", encoding="utf-8")
    guard.reset_caches()
    assert guard.ensure_loaded_or_error() is not None

    # 合法加载 -> 热更新新增公开表生效
    acl_path.write_text(json.dumps(_make_base_acl(), ensure_ascii=False), encoding="utf-8")
    guard.reset_caches()
    u = policy.UserContext(user_id="06700593", dept_code="320622044", role="客户经理", is_active=True)
    assert guard.is_table_allowed("db2admin.dim_extra", u) is False

    updated = _make_base_acl(default_public_tables=["db2admin.dim_public", "db2admin.dim_extra"])
    time.sleep(0.02)
    acl_path.write_text(json.dumps(updated, ensure_ascii=False), encoding="utf-8")
    assert guard.is_table_allowed("db2admin.dim_extra", u) is True

    # 运行期写坏正则 -> 保旧快照（dim_extra 仍可访问）
    bad_regex = _make_base_acl()
    bad_regex["table_groups"]["broken"] = ["[unclosed"]
    time.sleep(0.02)
    acl_path.write_text(json.dumps(bad_regex, ensure_ascii=False), encoding="utf-8")
    assert guard.is_table_allowed("db2admin.dim_extra", u) is True


# 4. ss_dept 机构树展开、防环、truncated 拒更新、冷启动失败 Fail-Closed
def test_04_org_tree_subtree_cycle_truncated_and_cold_fail(biz_env, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[str] = []
    org_ctx = _uctx_ctx({"user_id": "06700002", "dept_code": "320622000", "role": "支行行长", "is_active": True})

    # 4a. 冷启动 ss_dept 失败 -> 严禁退化为 {dept_code}，必须报错拒绝
    _mock_sp(monkeypatch, dept_fail=True, captured_sqls=captured)
    res_cold_fail = asyncio.run(engine.execute_readonly_query("daas", "SELECT org_id FROM db2admin.t_loan", ctx=org_ctx))
    assert res_cold_fail["ok"] is False and res_cold_fail["retryable"] is True
    assert captured == []

    # 4b. truncated=True -> 冷启动同样拒载
    _mock_sp(monkeypatch, dept_truncated=True, captured_sqls=captured)
    res_trunc = asyncio.run(engine.execute_readonly_query("daas", "SELECT org_id FROM db2admin.t_loan", ctx=org_ctx))
    assert res_trunc["ok"] is False

    # 4c. 含自环/双向环的机构树 -> 正常展开不死循环，正确包含 320622000 -> 320622044 -> 320622045
    cyclic_rows = [
        {"id": "320622000", "parent_id": "320622000"},  # 自环
        {"id": "320622044", "parent_id": "320622000"},
        {"id": "320622045", "parent_id": "320622044"},
        {"id": "320622000", "parent_id": "320622045"},  # 多跳环
    ]
    _mock_sp(monkeypatch, dept_rows=cyclic_rows, captured_sqls=captured)
    res_ok = asyncio.run(engine.execute_readonly_query("daas", "SELECT org_id FROM db2admin.t_loan", ctx=org_ctx))
    assert res_ok["ok"] is True
    assert "'320622000'" in captured[-1] and "'320622044'" in captured[-1] and "'320622045'" in captured[-1]

    # 4d. 运行期刷新失败时保留旧有效缓存
    biz_env["guard"].org_tree_mgr._expires_at = 0.0
    _mock_sp(monkeypatch, dept_fail=True, captured_sqls=captured)
    res_cached = asyncio.run(engine.execute_readonly_query("daas", "SELECT org_id FROM db2admin.t_loan", ctx=org_ctx))
    assert res_cached["ok"] is True


# 5. allowed_datasources 在 list_datasources 与查数工具双生效
def test_05_allowed_datasources_enforcement(biz_env, monkeypatch: pytest.MonkeyPatch) -> None:
    _mock_sp(monkeypatch)
    ctx = _uctx_ctx({"user_id": "06700001", "dept_code": "320600000", "is_active": True})

    ds_res = asyncio.run(engine.list_datasources(ctx=ctx))
    assert ds_res["ok"] is True
    assert [d["datasource"] for d in ds_res["datasources"]] == ["daas"]

    q_res = asyncio.run(engine.execute_readonly_query("hr_internal", "SELECT org_id FROM db2admin.t_loan", ctx=ctx))
    assert q_res["ok"] is False and q_res["policy_blocked"] is True


# 6. list_tables 正则授权且底表 > 200 时不截断漏表
def test_06_list_tables_regex_over_200_no_truncation(biz_env, monkeypatch: pytest.MonkeyPatch) -> None:
    big_tables = {f"ods.raw_{i:03d}": {"level": "A", "org_col": "org_id"} for i in range(250)}
    for j in range(15):
        big_tables[f"bcas.e_dpst_{j:03d}"] = {"level": "A", "org_col": "org_id"}

    biz_env["row_path"].write_text(
        json.dumps({"schema_version": "1.0.0", "org_tree_query": {}, "tables": big_tables}),
        encoding="utf-8",
    )
    acl = _make_base_acl(
        table_groups={"dpst": [r"^bcas\.e_dpst_.*"]},
        table_grants=[{"groups": ["dpst"], "users": [], "dept_codes": [], "role_keywords": [], "min_seclevel": 0}],
        default_public_tables=[],
    )
    biz_env["acl_path"].write_text(json.dumps(acl), encoding="utf-8")
    biz_env["guard"].reset_caches()

    ctx = _uctx_ctx({"user_id": "06700593", "dept_code": "320622044", "role": "客户经理", "is_active": True})
    res = asyncio.run(engine.list_tables("daas", limit=200, ctx=ctx))
    assert res["ok"] is True
    assert res["count"] == 15
    assert all(t["table_name"].startswith("bcas.e_dpst_") for t in res["tables"])


# 7. 9 个工具全保留；口径/血缘/变更标注未授权表；golden_sql 过滤；_presentation_rule 生效
def test_07_all_9_tools_caliber_annotation_golden_filter_and_presentation(
    biz_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _mock_sp(monkeypatch)
    ctx = _uctx_ctx({"user_id": "06700593", "dept_code": "320622044", "role": "客户经理", "is_active": True})

    g_res = asyncio.run(engine.search_golden_sql("存款", datasource="daas", ctx=ctx))
    assert g_res["ok"] is True and g_res["count"] == 1
    assert g_res["items"][0]["tables_used"] == ["db2admin.t_loan"]
    assert "_presentation_rule" in g_res

    for fn_call in (
        engine.search_sp_catalog("存款", ctx=ctx),
        engine.trace_sp_lineage("db2admin.t_loan", ctx=ctx),
        engine.get_sp_detail("P_DEMO", ctx=ctx),
        engine.diagnose_sp_changes("db2admin.t_loan", ctx=ctx),
    ):
        r = asyncio.run(fn_call)
        assert r["ok"] is True
        assert "ods.secret_core_txn" in r["restricted_tables"]
        assert "_presentation_rule" in r


# 8. describe_table 强制 sample_rows=0、剥离 sample_rows 并注入 _row_policy_hint
def test_08_describe_table_strips_samples_and_injects_hint(biz_env, monkeypatch: pytest.MonkeyPatch) -> None:
    _mock_sp(monkeypatch)
    ctx = _uctx_ctx({"user_id": "06700002", "dept_code": "320622044", "role": "支行行长", "is_active": True})

    res = asyncio.run(engine.describe_table("daas", "dalk.ticm_db_deal", sample_rows=10, ctx=ctx))
    assert res["ok"] is True
    assert "sample_rows" not in res
    hint = res["_row_policy_hint"]
    assert hint["scope"] == "org"
    assert hint["no_select_star"] is True
    assert "rtranname" in hint["forbidden_filter_or_func_columns"]
    assert "crt_no='067'" in hint["auto_injected_filters"]
    assert "请勿手工限定单个机构号" in hint["guidance"]


# 9. 高危语法拦截、无 schema 表拦截、CTE/UNION 注入且无外层子查询包裹
def test_09_sql_syntax_blocks_cte_union_and_no_derived_wrapper(biz_env, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[str] = []
    _mock_sp(monkeypatch, captured_sqls=captured)
    ctx = _uctx_ctx({"user_id": "06700003", "dept_code": "320622044", "role": "客户经理", "is_active": True})

    for bad_sql in (
        "SELECT org_id FROM t_loan",  # 无 schema
        "SELECT a.org_id FROM db2admin.t_loan a RIGHT JOIN db2admin.t_mgr b ON a.org_id = b.dept_id",
        "SELECT a.org_id FROM db2admin.t_loan a FULL OUTER JOIN db2admin.t_mgr b ON a.org_id = b.dept_id",
        "SELECT a.org_id FROM db2admin.t_loan a NATURAL JOIN db2admin.t_mgr b",
        "SELECT a.org_id FROM db2admin.t_loan a JOIN db2admin.t_mgr b USING (org_id)",
        "SELECT a.org_id FROM db2admin.t_loan a, db2admin.t_mgr b",
        "SELECT a.org_id FROM (SELECT org_id FROM db2admin.t_loan) a, ods.secret_tbl b",
        "SELECT org_id FROM ods.secret_tbl",
    ):
        res = asyncio.run(engine.execute_readonly_query("daas", bad_sql, ctx=ctx))
        assert res["ok"] is False and res["policy_blocked"] is True, bad_sql
    assert captured == []

    # CTE + UNION 各分支均被顶层 WHERE 注入，且无子查询包裹物理表
    union_sql = (
        "WITH c AS (SELECT org_id FROM db2admin.t_loan) "
        "SELECT org_id FROM c "
        "UNION ALL "
        "SELECT dept_id AS org_id FROM db2admin.t_mgr"
    )
    res_ok = asyncio.run(engine.execute_readonly_query("daas", union_sql, ctx=ctx))
    assert res_ok["ok"] is True
    rewritten = captured[-1]
    assert "mgr_id = '06700003'" in rewritten
    assert "emp_no = '06700003'" in rewritten
    assert "FROM (SELECT" not in rewritten


# 10. OR 1=1 括号合取防护、LEFT JOIN 右表注入 ON、NC 表三档强制 crt_no='067'、org 档禁查 C 级表
def test_10_where_paren_left_join_nc_tenant_and_org_vs_c_level(
    biz_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[str] = []
    _mock_sp(monkeypatch, captured_sqls=captured)

    self_ctx = _uctx_ctx({"user_id": "06700003", "dept_code": "320622044", "role": "客户经理", "is_active": True})
    res_or = asyncio.run(
        engine.execute_readonly_query("daas", "SELECT org_id FROM db2admin.t_loan WHERE org_id = 'x' OR 1 = 1", ctx=self_ctx)
    )
    assert res_or["ok"] is True
    assert "(org_id = 'x' OR 1 = 1) AND mgr_id = '06700003'" in captured[-1]

    # LEFT JOIN 右表注入到 ON，主表注入到 WHERE
    lj_sql = (
        "SELECT a.org_id, b.dept_id FROM db2admin.t_loan a "
        "LEFT JOIN db2admin.t_mgr b ON a.mgr_id = b.emp_no"
    )
    res_lj = asyncio.run(engine.execute_readonly_query("daas", lj_sql, ctx=self_ctx))
    assert res_lj["ok"] is True
    assert "ON (a.mgr_id = b.emp_no) AND b.emp_no = '06700003'" in captured[-1]
    assert "WHERE a.mgr_id = '06700003'" in captured[-1]

    # bank 档查 NC 表仍强制 crt_no = '067'
    bank_ctx = _uctx_ctx({"user_id": "06700001", "dept_code": "320600000", "role": "总行", "is_active": True})
    res_nc = asyncio.run(engine.execute_readonly_query("daas", "SELECT orgid FROM dalk.ticm_db_deal", ctx=bank_ctx))
    assert res_nc["ok"] is True
    assert "crt_no = '067'" in captured[-1]

    # org 档查纯 C 级表 Fail-Closed 拒绝
    org_ctx = _uctx_ctx({"user_id": "06700002", "dept_code": "320622044", "role": "支行行长", "is_active": True})
    res_c = asyncio.run(engine.execute_readonly_query("daas", "SELECT user_id FROM bak.c_only_work", ctx=org_ctx))
    assert res_c["ok"] is False and res_c["policy_blocked"] is True


# 11. 列级白名单与侧信道对抗
def test_11_column_whitelist_and_side_channel_blocks(biz_env, monkeypatch: pytest.MonkeyPatch) -> None:
    _mock_sp(monkeypatch)
    ctx = _uctx_ctx({"user_id": "06700003", "dept_code": "320622044", "role": "客户经理", "is_active": True})

    for bad_sql in (
        "SELECT * FROM db2admin.t_loan",
        "SELECT a.* FROM db2admin.t_loan a",
        "SELECT org_id FROM db2admin.t_loan WHERE mgr_name LIKE '张%'",
        "SELECT org_id FROM db2admin.t_loan ORDER BY mgr_name",
        "SELECT MAX(mgr_name) FROM db2admin.t_loan",
        "SELECT mgr_name || '' FROM db2admin.t_loan",
        "SELECT CAST(mgr_name AS STRING) FROM db2admin.t_loan",
        "SELECT mgr_name AS x FROM db2admin.t_loan ORDER BY 1",
    ):
        res = asyncio.run(engine.execute_readonly_query("daas", bad_sql, ctx=ctx))
        assert res["ok"] is False and res["policy_blocked"] is True, bad_sql

    res_cnt = asyncio.run(engine.execute_readonly_query("daas", "SELECT COUNT(*) AS cnt FROM db2admin.t_loan", ctx=ctx))
    assert res_cnt["ok"] is True


# 12. AS 别名、UNION 位置传播脱敏、单字母精准匹配不误伤及禁止通用长度>=5放行
def test_12_alias_union_exact_short_col_and_no_len5_passthrough(
    biz_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _uctx_ctx({"user_id": "06700003", "dept_code": "320622044", "role": "客户经理", "is_active": True})

    # AS 别名大小写 + 单字母列 b 不误伤 balance
    _mock_sp(monkeypatch, query_rows=[{"X": "张三", "B": "李四", "balance": 12345.67}])
    r_alias = asyncio.run(
        engine.execute_readonly_query(
            "daas",
            "SELECT a.mgr_name AS x, b.b, a.org_id AS balance FROM db2admin.t_loan a INNER JOIN db2admin.t_short_col b ON a.mgr_id = b.h",
            ctx=ctx,
        )
    )
    assert r_alias["ok"] is True
    assert r_alias["rows"][0]["X"] == "张*"
    assert r_alias["rows"][0]["B"] == "李*"
    assert r_alias["rows"][0]["balance"] == 12345.67

    # UNION 第二分支命中脱敏列 -> 第一分支列名 col1 脱敏
    _mock_sp(monkeypatch, query_rows=[{"col1": "王五"}])
    r_union = asyncio.run(
        engine.execute_readonly_query(
            "daas",
            "SELECT '占位' AS col1 FROM db2admin.dim_public UNION ALL SELECT mgr_name FROM db2admin.t_loan",
            ctx=ctx,
        )
    )
    assert r_union["ok"] is True and r_union["rows"][0]["col1"] == "王*"

    # business 模式禁用 len >= 5 长度放行，未命中对公关键词的 5 字姓名必须脱敏
    _mock_sp(monkeypatch, query_rows=[{"cust_name": "欧阳娜娜五", "customername": "江苏如皋农村商业银行"}])
    r_len5 = asyncio.run(
        engine.execute_readonly_query("daas", "SELECT cust_name, customername FROM db2admin.t_cust_generic", ctx=ctx)
    )
    assert r_len5["ok"] is True
    assert r_len5["rows"][0]["cust_name"] == "欧****"
    assert r_len5["rows"][0]["customername"] == "江苏如皋农村商业银行"


# 13. 真实数据形态对抗：无 level 表、中文列名/保留字反引号、单表无别名不生成三段式、同表自连接
def test_13_real_data_shapes_no_level_chinese_reserved_and_self_join(
    biz_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[str] = []
    _mock_sp(monkeypatch, captured_sqls=captured, query_rows=[{"姓名": "赵六", "user": "钱七", "name": "孙八"}])

    org_ctx = _uctx_ctx({"user_id": "06700002", "dept_code": "320622044", "role": "支行行长", "is_active": True})
    bank_ctx = _uctx_ctx({"user_id": "06700001", "dept_code": "320600000", "role": "总行", "is_active": True})
    self_ctx = _uctx_ctx({"user_id": "06700003", "dept_code": "320622044", "role": "客户经理", "is_active": True})

    # 无 level 非公开表在 org/self 档 Fail-Closed 拒绝，在 bank 档放行且注入租户与脱敏
    assert asyncio.run(engine.execute_readonly_query("daas", "SELECT name FROM rlzy.e_salary_detail", ctx=org_ctx))["ok"] is False
    assert asyncio.run(engine.execute_readonly_query("daas", "SELECT tax_user FROM dalk.afa_tip_taxinfo", ctx=self_ctx))["ok"] is False

    res_bank_no_lvl = asyncio.run(
        engine.execute_readonly_query("daas", "SELECT tax_user FROM dalk.afa_tip_taxinfo", ctx=bank_ctx)
    )
    assert res_bank_no_lvl["ok"] is True and "crt_no = '067'" in captured[-1]
    res_bank_sal = asyncio.run(
        engine.execute_readonly_query("daas", "SELECT name FROM rlzy.e_salary_detail", ctx=bank_ctx)
    )
    assert res_bank_sal["ok"] is True and res_bank_sal["rows"][0]["name"] == "孙*"

    # 中文列名与保留字列名输出 Hive 反引号且单表不生成三段式 schema.table.col
    res_cn = asyncio.run(engine.execute_readonly_query("daas", "SELECT `姓名` FROM db2admin.t_cn_cols", ctx=self_ctx))
    assert res_cn["ok"] is True
    assert "`推荐人工号` = '06700003'" in captured[-1]
    assert "db2admin.t_cn_cols." not in captured[-1]
    assert res_cn["rows"][0]["姓名"] == "赵*"

    res_resv = asyncio.run(engine.execute_readonly_query("daas", "SELECT `user` FROM db2admin.t_reserved", ctx=self_ctx))
    assert res_resv["ok"] is True and "`user` = '06700003'" in captured[-1]
    assert res_resv["rows"][0]["user"] == "钱*"

    # 同表自连接：无别名拒，双别名均注入
    bad_self_join = "SELECT a.org_id FROM db2admin.t_loan a INNER JOIN db2admin.t_loan ON a.org_id = db2admin.t_loan.org_id"
    assert asyncio.run(engine.execute_readonly_query("daas", bad_self_join, ctx=self_ctx))["ok"] is False

    good_self_join = "SELECT a.org_id FROM db2admin.t_loan a INNER JOIN db2admin.t_loan b ON a.org_id = b.org_id"
    assert asyncio.run(engine.execute_readonly_query("daas", good_self_join, ctx=self_ctx))["ok"] is True
    assert "a.mgr_id = '06700003'" in captured[-1] and "b.mgr_id = '06700003'" in captured[-1]


# 14. 跨 CTE 污点传播
def test_14_cross_cte_taint_propagation(biz_env, monkeypatch: pytest.MonkeyPatch) -> None:
    _mock_sp(monkeypatch, query_rows=[{"x": "周九"}])
    ctx = _uctx_ctx({"user_id": "06700003", "dept_code": "320622044", "role": "客户经理", "is_active": True})

    for bad_cte in (
        "WITH c AS (SELECT mgr_name AS x FROM db2admin.t_loan) SELECT SUBSTR(x, 1, 1) FROM c",
        "WITH c AS (SELECT mgr_name AS x FROM db2admin.t_loan) SELECT x FROM c WHERE x LIKE '张%'",
        "WITH c AS (SELECT mgr_name AS x FROM db2admin.t_loan) SELECT x FROM c ORDER BY x",
    ):
        r = asyncio.run(engine.execute_readonly_query("daas", bad_cte, ctx=ctx))
        assert r["ok"] is False and r["policy_blocked"] is True, bad_cte

    ok_cte = "WITH c AS (SELECT mgr_name AS x FROM db2admin.t_loan) SELECT x FROM c"
    r_ok = asyncio.run(engine.execute_readonly_query("daas", ok_cte, ctx=ctx))
    assert r_ok["ok"] is True and r_ok["rows"][0]["x"] == "周*"


# 15. 审计日志双留痕验证
def test_15_audit_log_records_scope_raw_rewritten_and_denial(
    biz_env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _mock_sp(monkeypatch)
    ctx = _uctx_ctx({"user_id": "06700003", "dept_code": "320622044", "role": "客户经理", "is_active": True})

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="daas-query"):
        asyncio.run(engine.execute_readonly_query("daas", "SELECT org_id FROM db2admin.t_loan", ctx=ctx))
        asyncio.run(engine.execute_readonly_query("daas", "SELECT * FROM db2admin.t_loan", ctx=ctx))

    archives = [
        json.loads(r.message.split("[QUERY_ARCHIVE]", 1)[1].strip())
        for r in caplog.records
        if "[QUERY_ARCHIVE]" in r.message
    ]
    assert len(archives) == 2
    ok_rec, deny_rec = archives
    assert ok_rec["hit_scope"] == "self"
    assert ok_rec["raw_sql"] == "SELECT org_id FROM db2admin.t_loan"
    assert "mgr_id = '06700003'" in ok_rec["rewritten_sql"]
    assert ok_rec["denial_reason"] == ""

    assert deny_rec["hit_scope"] == "self"
    assert deny_rec["raw_sql"] == "SELECT * FROM db2admin.t_loan"
    assert deny_rec["rewritten_sql"] == ""
    assert "SELECT *" in deny_rec["denial_reason"]


# 16. 真实 223KB row_policy.json 加载 + daas-biz 薄壳子进程验证
def test_16_real_row_policy_and_daas_biz_thin_shell() -> None:
    real_row_path = BIZ_DIR / "rules" / "row_policy.json"
    assert real_row_path.is_file()
    raw = json.loads(real_row_path.read_text(encoding="utf-8"))
    assert len(raw["tables"]) == 2920

    script = (
        "import asyncio, json, runpy, sys\n"
        f"sys.path.insert(0, {str(BIZ_DIR)!r})\n"
        "ns = runpy.run_path('server.py', run_name='daas_biz_test')\n"
        "import engine, policy\n"
        "p = policy.load_policy()\n"
        "resp = asyncio.run(engine.healthz(None))\n"
        "payload = json.loads(resp.body.decode('utf-8'))\n"
        "guard = engine.get_biz_guard()\n"
        "err = guard.ensure_loaded_or_error()\n"
        "print(json.dumps({'mode': p.audience_mode, 'healthz': payload, 'err': err, 'tables': len(guard.policy_mgr.row_policy.tables)}))\n"
    )
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"MCP_SERVICE_NAME", "MCP_SERVICE_VERSION", "DAAS_AUDIENCE_MODE", "DAAS_BUSINESS_ACL_PATH", "DAAS_ROW_POLICY_PATH"}
    }
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(BIZ_DIR),
        env=clean_env,
        capture_output=True,
        text=True,
        check=True,
    )
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["mode"] == "business"
    assert out["healthz"]["service"] == "daas-biz"
    biz_manifest = json.loads((BIZ_DIR / "manifest.json").read_text(encoding="utf-8"))
    assert out["healthz"]["version"] == biz_manifest["version"]
    assert out["healthz"]["audience_mode"] == "business"
    assert out["err"] is None
    assert out["tables"] == 2920


# 17. 审计复核回归：单表表名限定列、SELECT 别名/GROUP BY 序号、相关子查询外层污点、ACL 新表候选集
def test_17_audit_regressions_unaliased_qualifier_alias_groupby_correlated_and_acl_candidates(
    biz_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _mock_sp(monkeypatch, query_rows=[{"mgr_name": "张三"}])
    self_ctx = _uctx_ctx({"user_id": "06700003", "dept_code": "320622044", "role": "客户经理", "is_active": True})
    bank_ctx = _uctx_ctx({"user_id": "06700001", "dept_code": "320600000", "role": "总行", "is_active": True})

    # P1-1: 单表无别名但写 表名.列 或 schema.表名.列，禁止绕过 WHERE 盲注且返回必须脱敏
    for bad_qualified in (
        "SELECT t_loan.mgr_name FROM db2admin.t_loan WHERE t_loan.mgr_name LIKE '张%'",
        "SELECT db2admin.t_loan.mgr_name FROM db2admin.t_loan WHERE db2admin.t_loan.mgr_name LIKE '张%'",
    ):
        r = asyncio.run(engine.execute_readonly_query("daas", bad_qualified, ctx=self_ctx))
        assert r["ok"] is False and r["policy_blocked"] is True, bad_qualified

    r_ok_qual = asyncio.run(engine.execute_readonly_query("daas", "SELECT t_loan.mgr_name FROM db2admin.t_loan", ctx=self_ctx))
    assert r_ok_qual["ok"] is True and r_ok_qual["rows"][0]["mgr_name"] == "张*"

    # P1-2: SELECT 受污点别名在 ORDER BY / GROUP BY / HAVING / 表达式、以及 GROUP BY <序号> 侧信道拦截
    for bad_alias_or_group_idx in (
        "SELECT mgr_name AS x FROM db2admin.t_loan ORDER BY x",
        "SELECT mgr_name AS x, COUNT(*) AS cnt FROM db2admin.t_loan GROUP BY x",
        "SELECT mgr_name AS x, COUNT(*) AS cnt FROM db2admin.t_loan GROUP BY 1",
        "SELECT org_id, mgr_name AS x, COUNT(*) AS cnt FROM db2admin.t_loan GROUP BY org_id, 2",
        "SELECT mgr_name AS x FROM db2admin.t_loan ORDER BY SUBSTR(x, 1, 1)",
    ):
        r = asyncio.run(engine.execute_readonly_query("daas", bad_alias_or_group_idx, ctx=self_ctx))
        assert r["ok"] is False and r["policy_blocked"] is True, bad_alias_or_group_idx

    # P1-3: 相关子查询引用外层表受限列（含别名引用、未限定列、外层单表无别名及嵌套 UNION）
    for bad_correlated in (
        "SELECT a.org_id FROM db2admin.t_loan a WHERE EXISTS (SELECT 1 FROM db2admin.dim_public b WHERE a.mgr_name LIKE '张%')",
        "SELECT a.org_id FROM db2admin.t_loan a WHERE EXISTS (SELECT 1 FROM db2admin.dim_public b WHERE mgr_name LIKE '张%')",
        "SELECT org_id FROM db2admin.t_loan WHERE EXISTS (SELECT 1 FROM db2admin.dim_public b WHERE t_loan.mgr_name LIKE '张%')",
        (
            "SELECT a.org_id FROM db2admin.t_loan a WHERE EXISTS ("
            "SELECT 1 FROM db2admin.dim_public b UNION ALL "
            "SELECT 1 FROM db2admin.dim_public c WHERE a.mgr_name LIKE '张%'"
            ")"
        ),
    ):
        r = asyncio.run(engine.execute_readonly_query("daas", bad_correlated, ctx=self_ctx))
        assert r["ok"] is False and r["policy_blocked"] is True, bad_correlated

    # 同别名遮蔽不应误伤（内层 b 重名别名 a 指向无脱敏列表时允许）
    ok_shadow = (
        "SELECT a.org_id FROM db2admin.t_loan a "
        "WHERE EXISTS (SELECT 1 FROM db2admin.dim_public a WHERE a.code = '1')"
    )
    assert asyncio.run(engine.execute_readonly_query("daas", ok_shadow, ctx=self_ctx))["ok"] is True

    # P2: 仅在 business_acl.json table_groups/table_grants 精确配置、row_policy.json 未收录的新表应出现在 list_tables
    acl_path = biz_env["acl_path"]
    acl_data = json.loads(acl_path.read_text(encoding="utf-8"))
    acl_data["table_groups"]["extra_bank_group"] = ["ads.new_summary_only_in_acl"]
    acl_data["table_grants"].append(
        {"groups": ["extra_bank_group"], "tables": ["ads.direct_grant_only_in_acl"], "users": ["06700001"]}
    )
    acl_path.write_text(json.dumps(acl_data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.utime(acl_path, (acl_path.stat().st_atime + 2, acl_path.stat().st_mtime + 2))

    listed = asyncio.run(engine.list_tables("daas", keyword="only_in_acl", ctx=bank_ctx))
    assert listed["ok"] is True
    names = {item["table_name"] for item in listed["tables"]}
    assert names == {"ads.new_summary_only_in_acl", "ads.direct_grant_only_in_acl"}
