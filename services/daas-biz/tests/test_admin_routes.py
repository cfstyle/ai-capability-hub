# -*- coding: utf-8 -*-
"""daas-biz 内部管理路由（/internal/admin/rules & /internal/admin/dry-run）单测。"""

from __future__ import annotations

import asyncio
import base64
import json
import sys
from pathlib import Path

import pytest
from starlette.testclient import TestClient

_BIZ_DIR = Path(__file__).resolve().parents[1]
_QUERY_DIR = _BIZ_DIR.parent / "daas-query"
for _p in (str(_QUERY_DIR), str(_BIZ_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import server as biz_server  # noqa: E402


def _encode_ctx(payload: dict) -> str:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return "base64:" + base64.b64encode(raw).decode("ascii")


@pytest.fixture()
def biz_app_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    acl_path = tmp_path / "business_acl.json"
    row_policy_path = tmp_path / "row_policy.json"

    acl_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0.0",
                "self_fallback_to_org_when_no_work_col": False,
                "allowed_datasources": ["daas"],
                "scope_rules": {
                    "bank": {"users": ["06700001"], "dept_codes": []},
                    "org": {
                        "users": [],
                        "dept_codes": [],
                        "role_keywords": ["行长"],
                        "exclude_role_keywords": ["助理"],
                    },
                    "self": {"users": [], "dept_codes": [], "role_keywords": []},
                },
                "table_groups": {
                    "loan": ["dm.loan_detail"],
                },
                "table_grants": [
                    {
                        "groups": ["loan"],
                        "users": [],
                        "dept_codes": [],
                        "role_keywords": [],
                        "min_seclevel": 0,
                    }
                ],
                "default_public_tables": ["pub.dim_branch"],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    row_policy_path.write_text(
        json.dumps(
            {
                "org_tree_query": {
                    "table": "db2admin.ss_dept",
                    "id_col": "id",
                    "parent_col": "parent_id",
                    "ttl_seconds": 300,
                },
                "tables": {
                    "dm.loan_detail": {
                        "level": "A",
                        "org_col": "org_code",
                        "work_col": "mgr_no",
                        "tenant_col": "",
                        "tenant_val": "",
                        "mask_cols": ["cust_name"],
                    }
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("DAAS_BUSINESS_ACL_PATH", str(acl_path))
    monkeypatch.setenv("DAAS_ROW_POLICY_PATH", str(row_policy_path))
    monkeypatch.setenv("HUB_INTERNAL_SERVICE_SECRET", "biz-sec-2026")
    biz_server._biz_guard.reset_caches()
    return biz_server._biz_guard


def test_internal_routes_not_exposed_as_mcp_tools(biz_app_env):
    async def _list():
        tools = await biz_server.mcp.list_tools()
        return [t.name for t in tools]

    tool_names = asyncio.run(_list())
    assert "internal_admin_rules" not in tool_names
    assert "internal_admin_dry_run" not in tool_names
    assert not any("admin" in name or "dry_run" in name for name in tool_names)


def test_internal_admin_rules_and_auth(biz_app_env):
    app = biz_server.mcp.http_app()
    with TestClient(app) as client:
        # 缺少/错误密钥 -> 403
        assert client.get("/internal/admin/rules").status_code == 403
        assert (
            client.get("/internal/admin/rules", headers={"X-Internal-Secret": "wrong"}).status_code
            == 403
        )
        assert (
            client.post("/internal/admin/dry-run", headers={"X-Internal-Secret": "wrong"}).status_code
            == 403
        )

        r = client.get("/internal/admin/rules", headers={"X-Internal-Secret": "biz-sec-2026"})
        assert r.status_code == 200
        body = r.json()
        assert body["loaded"] is True
        assert body["error"] is None
        assert body["business_acl"]["allowed_datasources"] == ["daas"]
        assert body["row_policy"]["table_count"] == 1
        assert body["row_policy"]["tables"][0]["table_name"] == "dm.loan_detail"


def test_internal_admin_dry_run_scopes_and_guardrails(biz_app_env):
    app = biz_server.mcp.http_app()
    sec_hdr = {"X-Internal-Secret": "biz-sec-2026"}

    bank_ctx = _encode_ctx(
        {"user_id": "06700001", "name": "总行", "dept_code": "067000000", "role": "主管", "is_active": True}
    )
    org_ctx = _encode_ctx(
        {"user_id": "06700002", "name": "支行长", "dept_code": "067001000", "role": "支行行长", "is_active": True}
    )
    self_ctx = _encode_ctx(
        {"user_id": "06700003", "name": "客户经理", "dept_code": "067001001", "role": "客户经理", "is_active": True}
    )
    inactive_ctx = _encode_ctx(
        {"user_id": "06700004", "name": "离职", "dept_code": "067001001", "role": "客户经理", "is_active": False}
    )

    with TestClient(app) as client:
        # 1. 缺失上下文 / 非在职员工
        r_miss = client.post("/internal/admin/dry-run", headers=sec_hdr, json={})
        assert r_miss.status_code == 200
        assert r_miss.json()["ok"] is False
        assert r_miss.json()["scope"] == "none"

        r_inact = client.post(
            "/internal/admin/dry-run",
            headers={**sec_hdr, "X-Hub-User-Context": inactive_ctx},
            json={},
        )
        assert r_inact.status_code == 200
        assert r_inact.json()["ok"] is False

        # 2. bank 档放行并记录脱敏列
        r_bank = client.post(
            "/internal/admin/dry-run",
            headers={**sec_hdr, "X-Hub-User-Context": bank_ctx},
            json={"sql": "SELECT cust_name, amt FROM dm.loan_detail"},
        )
        assert r_bank.status_code == 200
        d_bank = r_bank.json()
        assert d_bank["ok"] is True
        assert d_bank["scope"] == "bank"
        assert d_bank["sql_result"]["ok"] is True
        assert "cust_name" in d_bank["sql_result"]["force_person_mask_columns"]

        # 3. org 档冷启动无机构树缓存时优雅降级不 500
        r_org_cold = client.post(
            "/internal/admin/dry-run",
            headers={**sec_hdr, "X-Hub-User-Context": org_ctx},
            json={"sql": "SELECT amt FROM dm.loan_detail"},
        )
        assert r_org_cold.status_code == 200
        d_org_cold = r_org_cold.json()
        assert d_org_cold["scope"] == "org"
        assert d_org_cold["sql_result"]["ok"] is False
        assert "机构树" in d_org_cold["sql_result"]["denial_reason"]

        # 4. org 档命中预载机构树缓存时正确改写 IN 条件
        biz_app_env.org_tree_mgr._loaded = True
        biz_app_env.org_tree_mgr._expires_at = 1e18
        biz_app_env.org_tree_mgr._known_nodes = {"067001000", "067001001"}
        biz_app_env.org_tree_mgr._children_map = {"067001000": ["067001001"]}
        r_org_ok = client.post(
            "/internal/admin/dry-run",
            headers={**sec_hdr, "X-Hub-User-Context": org_ctx},
            json={"sql": "SELECT amt FROM dm.loan_detail"},
        )
        d_org_ok = r_org_ok.json()
        assert d_org_ok["sql_result"]["ok"] is True
        assert "org_code IN" in d_org_ok["sql_result"]["rewritten_sql"].upper().replace("ORG_CODE IN", "org_code IN")
        assert "067001000" in d_org_ok["sql_result"]["rewritten_sql"]
        assert "067001001" in d_org_ok["sql_result"]["rewritten_sql"]

        # 5. self 档自动注入工号条件，且拦截越权表与姓名侧信道
        r_self = client.post(
            "/internal/admin/dry-run",
            headers={**sec_hdr, "X-Hub-User-Context": self_ctx},
            json={"sql": "SELECT amt FROM dm.loan_detail"},
        )
        d_self = r_self.json()
        assert d_self["scope"] == "self"
        assert d_self["sql_result"]["ok"] is True
        assert "06700003" in d_self["sql_result"]["rewritten_sql"]

        r_unauth = client.post(
            "/internal/admin/dry-run",
            headers={**sec_hdr, "X-Hub-User-Context": self_ctx},
            json={"sql": "SELECT x FROM secret.salary"},
        )
        assert r_unauth.json()["sql_result"]["ok"] is False

        r_side = client.post(
            "/internal/admin/dry-run",
            headers={**sec_hdr, "X-Hub-User-Context": self_ctx},
            json={"sql": "SELECT amt FROM dm.loan_detail WHERE cust_name = '张三'"},
        )
        assert r_side.json()["sql_result"]["ok"] is False
