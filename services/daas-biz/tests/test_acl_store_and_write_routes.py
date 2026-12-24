# -*- coding: utf-8 -*-
"""Step 3B 单测：daas-biz acl_store 与可写管理路由（校验/原子写入/备份/回滚/热重载）。"""

from __future__ import annotations

import asyncio
import base64
import copy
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


def _base_acl() -> dict:
    return {
        "schema_version": "1.0.0",
        "self_fallback_to_org_when_no_work_col": False,
        "allowed_datasources": ["daas"],
        "scope_rules": {
            "bank": {"users": ["06700001"], "dept_codes": []},
            "org": {
                "users": [],
                "dept_codes": [],
                "role_keywords": ["行长"],
                "exclude_role_keywords": ["助理", "实习"],
            },
            "self": {"users": [], "dept_codes": [], "role_keywords": ["客户经理"]},
        },
        "table_groups": {
            "retail_deposit": ["dm.loan_detail"],
        },
        "table_grants": [
            {
                "groups": ["retail_deposit"],
                "users": [],
                "dept_codes": [],
                "role_keywords": ["客户经理", "行长"],
                "min_seclevel": 0,
            }
        ],
        "default_public_tables": [],
    }


@pytest.fixture()
def writable_biz_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    acl_path = tmp_path / "business_acl.json"
    row_policy_path = tmp_path / "row_policy.json"

    acl_path.write_text(
        json.dumps(_base_acl(), ensure_ascii=False, indent=2) + "\n",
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
            indent=2,
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("DAAS_BUSINESS_ACL_PATH", str(acl_path))
    monkeypatch.setenv("DAAS_ROW_POLICY_PATH", str(row_policy_path))
    monkeypatch.setenv("HUB_INTERNAL_SERVICE_SECRET", "biz-write-sec-2026")
    biz_server._biz_guard.reset_caches()
    return acl_path, biz_server._biz_guard


def _headers(operator: str = "super_chen") -> dict[str, str]:
    return {
        "X-Internal-Secret": "biz-write-sec-2026",
        "X-Admin-Operator": operator,
    }


def test_writable_routes_not_exposed_as_mcp_tools(writable_biz_env):
    async def _list():
        tools = await biz_server.mcp.list_tools()
        return [t.name for t in tools]

    names = asyncio.run(_list())
    for name in names:
        assert "admin" not in name.lower()
        assert "rollback" not in name.lower()
        assert "acl" not in name.lower()


def test_validate_acl_valid_and_security_redlines(writable_biz_env):
    acl_path, _ = writable_biz_env
    original_bytes = acl_path.read_bytes()
    with TestClient(biz_server.mcp.http_app()) as client:
        # 1. 错误密钥拒绝
        bad_sec = client.post(
            "/internal/admin/rules/acl/validate",
            headers={"X-Internal-Secret": "wrong"},
            json={"business_acl": _base_acl()},
        )
        assert bad_sec.status_code == 403

        # 2. 合法草稿返回 valid=True + Diff
        draft = copy.deepcopy(_base_acl())
        draft["scope_rules"]["bank"]["users"].append("06700099")
        ok_resp = client.post(
            "/internal/admin/rules/acl/validate",
            headers=_headers(),
            json={"business_acl": draft},
        )
        assert ok_resp.status_code == 200, ok_resp.text
        data = ok_resp.json()
        assert data["valid"] is True
        assert data["has_changes"] is True
        assert data["diff_summary"]["added"] >= 1
        assert any("06700099" in ln for ln in data["diff_lines"])
        # validate 绝不修改磁盘
        assert acl_path.read_bytes() == original_bytes

        # 3. 红线拦截：scope_rules.bank.role_keywords 非空
        bad_bank_kw = copy.deepcopy(_base_acl())
        bad_bank_kw["scope_rules"]["bank"]["role_keywords"] = ["董事长"]
        r1 = client.post("/internal/admin/rules/acl/validate", headers=_headers(), json={"business_acl": bad_bank_kw})
        assert r1.status_code == 200
        assert r1.json()["valid"] is False
        assert "role_keywords" in r1.json()["error"]
        s1 = client.post("/internal/admin/rules/acl", headers=_headers(), json={"business_acl": bad_bank_kw})
        assert s1.status_code == 400
        assert acl_path.read_bytes() == original_bytes

        # 4. 跨档冲突：同一工号同时出现在 bank 与 self
        bad_dup = copy.deepcopy(_base_acl())
        bad_dup["scope_rules"]["self"]["users"] = ["06700001"]
        s2 = client.post("/internal/admin/rules/acl", headers=_headers(), json={"business_acl": bad_dup})
        assert s2.status_code == 400
        assert "06700001" in s2.json()["detail"]
        assert acl_path.read_bytes() == original_bytes

        # 5. 引用未定义 table_groups
        bad_grp = copy.deepcopy(_base_acl())
        bad_grp["table_grants"][0]["groups"] = ["not_defined_group"]
        s3 = client.post("/internal/admin/rules/acl", headers=_headers(), json={"business_acl": bad_grp})
        assert s3.status_code == 400
        assert "not_defined_group" in s3.json()["detail"]
        assert acl_path.read_bytes() == original_bytes


def test_save_backup_hot_reload_and_rollback(writable_biz_env):
    acl_path, _guard = writable_biz_env
    with TestClient(biz_server.mcp.http_app()) as client:
        # 初始员工 06708888 默认为 self 档
        user_ctx_hdr = _encode_ctx(
            {
                "user_id": "06708888",
                "name": "测试员",
                "dept_code": "067000100",
                "dept_name": "风险管理部",
                "role": "风控专员",
                "seclevel": 20,
                "is_active": True,
            }
        )
        before = client.post(
            "/internal/admin/dry-run",
            headers={**_headers(), "X-Hub-User-Context": user_ctx_hdr},
            json={"datasource": "daas"},
        )
        assert before.status_code == 200
        assert before.json()["scope"] == "self"

        # 写入新规则：把 06708888 加入 bank 档
        updated = copy.deepcopy(_base_acl())
        updated["scope_rules"]["bank"]["users"].append("06708888")
        save_resp = client.post(
            "/internal/admin/rules/acl",
            headers=_headers("super_chen"),
            json={"business_acl": updated, "comment": "新增风控全行查询权限"},
        )
        assert save_resp.status_code == 200, save_resp.text
        saved = save_resp.json()
        assert saved["ok"] is True
        backup_id = saved["backup_id"]
        assert backup_id.endswith(".json.bak")
        assert (acl_path.parent / ".backups" / backup_id).exists()

        # 审计文件写入校验
        audit_file = acl_path.parent / ".backups" / "acl_audit.jsonl"
        assert audit_file.exists()
        records = [json.loads(line) for line in audit_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert records[-1]["action"] == "update"
        assert records[-1]["operator"] == "super_chen"
        assert records[-1]["comment"] == "新增风控全行查询权限"

        # 无需重启进程，后续 dry-run 立即命中新规则
        after = client.post(
            "/internal/admin/dry-run",
            headers={**_headers(), "X-Hub-User-Context": user_ctx_hdr},
            json={"datasource": "daas"},
        )
        assert after.status_code == 200
        assert after.json()["scope"] == "bank"

        # 备份列表倒序返回且携带 operator/comment
        bk_list = client.get("/internal/admin/rules/backups", headers=_headers())
        assert bk_list.status_code == 200
        backups = bk_list.json()["backups"]
        assert len(backups) >= 1
        assert backups[0]["backup_id"] == backup_id
        assert backups[0]["operator"] == "super_chen"
        assert backups[0]["comment"] == "新增风控全行查询权限"

        # 路径穿越攻击拦截
        evil = client.post(
            "/internal/admin/rules/rollback",
            headers=_headers(),
            json={"backup_id": "../business_acl.json"},
        )
        assert evil.status_code == 400

        missing = client.post(
            "/internal/admin/rules/rollback",
            headers=_headers(),
            json={"backup_id": "business_acl.20990101_000000_abcdef.json.bak"},
        )
        assert missing.status_code == 404

        # 正常回滚恢复旧规则并生成 pre_rollback_backup_id
        rb = client.post(
            "/internal/admin/rules/rollback",
            headers=_headers("super_wang"),
            json={"backup_id": backup_id, "comment": "回滚误配"},
        )
        assert rb.status_code == 200, rb.text
        rb_data = rb.json()
        assert rb_data["ok"] is True
        assert rb_data["restored_backup_id"] == backup_id
        assert rb_data["pre_rollback_backup_id"] != backup_id
        assert (acl_path.parent / ".backups" / rb_data["pre_rollback_backup_id"]).exists()

        reverted = client.post(
            "/internal/admin/dry-run",
            headers={**_headers(), "X-Hub-User-Context": user_ctx_hdr},
            json={"datasource": "daas"},
        )
        assert reverted.status_code == 200
        assert reverted.json()["scope"] == "self"
