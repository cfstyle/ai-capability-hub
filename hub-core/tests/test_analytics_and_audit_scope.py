"""MCP 工具全景看板、单员工全景聚合、日志新字段与 hub:audit 只读权限单测"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from jose import jwt

from src.config import settings
from src.governance.auth import TokenPayload, current_user_cv, verify_token
from src.governance.middleware import GovernanceMiddleware
from src.main import app
from src.registry.models import PermissionRequestCreate, RegisteredTool, ServiceRegistration, ToolRiskLevel
from src.registry.store import RegistryStore, SHANGHAI_TZ


def _make_rgone_jwt(
    secret: str,
    *,
    sub: str,
    role: str = "admin",
    admin_role: str = "",
    hub_admin=None,
    scopes=None,
) -> str:
    now = datetime.now(timezone.utc)
    claims = {
        "sub": sub,
        "role": role,
        "iss": "rgone",
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(hours=1)).timestamp()),
    }
    if admin_role:
        claims["admin_role"] = admin_role
    if hub_admin is not None:
        claims["hub_admin"] = hub_admin
    if scopes is not None:
        claims["scopes"] = scopes
    return jwt.encode(claims, secret, algorithm="HS256")


def test_invocation_logs_migration_and_new_fields(tmp_path):
    """老表幂等迁移新增 risk_level/response_bytes，老记录回退 ''/0，新记录准确落库。"""
    db_file = tmp_path / "legacy_logs.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute(
        """
        CREATE TABLE invocation_logs (
            id TEXT PRIMARY KEY,
            timestamp TEXT NOT NULL,
            user_id TEXT NOT NULL,
            client_id TEXT NOT NULL,
            service_id TEXT NOT NULL,
            tool_name TEXT NOT NULL,
            params_summary TEXT NOT NULL,
            result_status TEXT NOT NULL,
            duration_ms REAL NOT NULL,
            client_ip TEXT DEFAULT '',
            trace_id TEXT DEFAULT '',
            response_summary TEXT DEFAULT '',
            user_question TEXT DEFAULT ''
        )
        """
    )
    ts_old = datetime.now(SHANGHAI_TZ).isoformat()
    conn.execute(
        """
        INSERT INTO invocation_logs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        ("old-1", ts_old, "u1", "cli", "svc", "old_tool", "{}", "success", 12.5, "10.0.0.1", "t1", "", ""),
    )
    conn.commit()
    conn.close()

    store = RegistryStore(db_path=str(db_file))
    # 连续执行两次验证幂等性
    asyncio.run(store.init_db())
    asyncio.run(store.init_db())

    asyncio.run(
        store.save_invocation_log(
            {
                "id": "new-1",
                "user_id": "u2",
                "client_id": "dsh",
                "service_id": "daas",
                "tool_name": "daas:query",
                "params_summary": {"sql": "select 1"},
                "result_status": "success",
                "duration_ms": 88.0,
                "client_ip": "10.0.0.2",
                "risk_level": "l2",
                "response_bytes": 4096,
            }
        )
    )

    items, total = asyncio.run(store.list_invocation_logs(limit=10))
    assert total == 2
    by_id = {item.id: item for item in items}
    assert by_id["old-1"].risk_level == ""
    assert by_id["old-1"].response_bytes == 0
    assert by_id["new-1"].risk_level == "L2"
    assert by_id["new-1"].response_bytes == 4096


def test_middleware_records_risk_level_and_raw_utf8_bytes(tmp_path):
    """中间件在截断 response_summary 前计算原始响应 UTF-8 字节数并记录工具 risk_level 快照。"""
    db_file = tmp_path / "mw_logs.db"
    store = RegistryStore(db_path=str(db_file))
    asyncio.run(store.init_db())

    async def _seed():
        await store.register_service(
            ServiceRegistration(
                service_id="biz",
                name="业务服务",
                endpoint_url="http://127.0.0.1:9999/mcp",
            )
        )
        await store.save_tools(
            "biz",
            [
                RegisteredTool(
                    id="biz:export_report",
                    service_id="biz",
                    name="export_report",
                    description="导出报表",
                    risk_level=ToolRiskLevel.L2,
                )
            ],
        )
        await store.grant_tools("u_emp", ["biz:export_report"], granted_by="admin")

    asyncio.run(_seed())

    big_payload = {"ok": True, "message": "中文内容" * 800}
    expected_bytes = len(json.dumps(big_payload, ensure_ascii=False, default=str).encode("utf-8"))

    async def _call_next(_ctx):
        return SimpleNamespace(is_error=False, structured_content=big_payload, content=[])

    mw = GovernanceMiddleware(store=store)
    ctx = SimpleNamespace(
        message=SimpleNamespace(name="biz__export_report", arguments={"id": 1}),
    )
    tok = current_user_cv.set(
        TokenPayload(sub="u_emp", client_id="dsh", scopes=["hub:services:read", "hub:tools:call"])
    )
    try:
        asyncio.run(mw.on_call_tool(ctx, _call_next))
    finally:
        current_user_cv.reset(tok)

    items, total = asyncio.run(store.list_invocation_logs(limit=5))
    assert total == 1
    assert items[0].risk_level == "L2"
    assert items[0].response_bytes == expected_bytes
    assert len(items[0].response_summary) <= 2000
    assert items[0].response_bytes > len(items[0].response_summary)


def test_verify_token_auditor_and_explicit_audit_scope(monkeypatch):
    """admin_role=auditor 仅授予 hub:audit，绝不授予 hub:admin；无 admin_role 但含 hub:audit 同样兼容。"""
    rgone_secret = "unit-test-rgone-secret-key-2026"
    monkeypatch.setenv("HUB_RGONE_JWT_SECRET", rgone_secret)
    monkeypatch.setenv("HUB_TRUST_RGONE_ADMIN_JWT", "true")

    auditor_tok = _make_rgone_jwt(
        rgone_secret, sub="aud_01", admin_role="auditor", hub_admin=False, scopes=[]
    )
    assert verify_token(auditor_tok).scopes == ["hub:audit"]

    # 即使令牌声称 hub:admin，只要 admin_role=auditor 也严禁授予 hub:admin
    auditor_escalate_tok = _make_rgone_jwt(
        rgone_secret, sub="aud_02", admin_role="auditor", hub_admin=True, scopes=["hub:admin"]
    )
    assert verify_token(auditor_escalate_tok).scopes == ["hub:audit"]

    # 未带 admin_role 但 scopes 显式包含 hub:audit
    explicit_audit_tok = _make_rgone_jwt(
        rgone_secret, sub="aud_03", scopes=["hub:audit"]
    )
    assert verify_token(explicit_audit_tok).scopes == ["hub:audit"]


def test_analytics_user_summary_and_auditor_rbac(tmp_path, monkeypatch):
    """验证 /stats/analytics、/stats/users/{user_id}/summary 聚合口径与 auditor 读写隔离。"""
    rgone_secret = "unit-test-rgone-analytics-secret"
    monkeypatch.setenv("HUB_RGONE_JWT_SECRET", rgone_secret)
    monkeypatch.setenv("HUB_TRUST_RGONE_ADMIN_JWT", "true")
    monkeypatch.setattr(settings, "admin_api_key", "test-admin-key-analytics")

    db_file = tmp_path / "analytics.db"
    store = RegistryStore(db_path=str(db_file))
    asyncio.run(store.init_db())

    now_sh = datetime.now(SHANGHAI_TZ)
    today_dt = now_sh.replace(hour=10, minute=0, second=0, microsecond=0)
    if today_dt > now_sh:
        today_dt = now_sh.replace(microsecond=0)
    two_days_ago = (now_sh - timedelta(days=2)).replace(hour=9, minute=0, second=0, microsecond=0)
    ten_days_ago = (now_sh - timedelta(days=10)).replace(hour=9, minute=0, second=0, microsecond=0)
    forty_days_ago = (now_sh - timedelta(days=40)).replace(hour=9, minute=0, second=0, microsecond=0)
    # 昨日 17:00 UTC == 今日 01:00 北京时间（验证跨零点按北京时间归日）
    utc_today_01 = (
        (now_sh.replace(hour=1, minute=0, second=0, microsecond=0) - timedelta(hours=8))
        .replace(tzinfo=timezone.utc)
    )
    if utc_today_01.astimezone(SHANGHAI_TZ) > now_sh:
        utc_today_01 = now_sh.astimezone(timezone.utc)

    seed_logs = [
        # 今日工具 A（6 个不同用户，验证 top_users 上限 5）
        ("a1", today_dt.isoformat(), "u1", "dsh", "svc1", "tool_a", "{}", "success", 100.0, "10.1.0.1", "t", "", "q1", "L0", 100),
        ("a2", utc_today_01.isoformat(), "u1", "dsh", "svc1", "tool_a", "{}", "success", 200.0, "10.1.0.2", "t", "", "q2", "L0", 200),
        ("a3", today_dt.isoformat(), "u2", "dsh", "svc1", "tool_a", "{}", "tool_error", 50.0, "10.1.0.3", "t", "", "q3", "L0", 50),
        ("a4", today_dt.isoformat(), "u3", "dsh", "svc1", "tool_a", "{}", "rejected: denied", 10.0, "10.1.0.4", "t", "", "q4", "L2", 10),
        ("a5", today_dt.isoformat(), "u4", "dsh", "svc1", "tool_a", "{}", "denied", 10.0, "10.1.0.5", "t", "", "q5", "L2", 10),
        ("a6", today_dt.isoformat(), "u5", "dsh", "svc1", "tool_a", "{}", "unauthorized", 10.0, "10.1.0.6", "t", "", "q6", "L3", 10),
        ("a7", today_dt.isoformat(), "u6", "dsh", "svc1", "tool_a", "{}", "success", 30.0, "10.1.0.7", "t", "", "q7", "L0", 30),
        # 近 7 天内（2 天前）u1 高风险调用 & 更多 IP（验证去重最多 5 个）
        ("b1", two_days_ago.isoformat(), "u1", "dsh", "svc2", "tool_b", "{}", "success", 80.0, "10.2.0.1", "t", "", "q8", "L2", 80),
        ("b2", (two_days_ago - timedelta(minutes=10)).isoformat(), "u1", "dsh", "svc2", "tool_c", "{}", "tool_error", 40.0, "10.2.0.2", "t", "", "q9", "L3", 40),
        ("b3", (two_days_ago - timedelta(minutes=20)).isoformat(), "u1", "dsh", "svc2", "tool_d", "{}", "rejected: policy", 20.0, "10.2.0.3", "t", "", "q10", "L2", 20),
        ("b4", (two_days_ago - timedelta(minutes=30)).isoformat(), "u1", "dsh", "svc2", "tool_e", "{}", "success", 60.0, "10.2.0.4", "t", "", "q11", "L1", 60),
        ("b5", (two_days_ago - timedelta(minutes=40)).isoformat(), "u1", "dsh", "svc2", "tool_f", "{}", "success", 60.0, "", "t", "", "q12", "L0", 60),
        # 10 天前（仅在 30d/90d 内）
        ("c1", ten_days_ago.isoformat(), "u1", "dsh", "svc2", "tool_b", "{}", "success", 100.0, "10.3.0.1", "t", "", "q13", "L3", 100),
        # 40 天前（仅在 90d 内）
        ("d1", forty_days_ago.isoformat(), "u1", "dsh", "svc2", "tool_b", "{}", "success", 100.0, "10.4.0.1", "t", "", "q14", "L2", 100),
    ]
    with store._get_connection() as conn:
        conn.executemany(
            """
            INSERT INTO invocation_logs (
                id, timestamp, user_id, client_id, service_id, tool_name,
                params_summary, result_status, duration_ms, client_ip,
                trace_id, response_summary, user_question, risk_level, response_bytes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            seed_logs,
        )
        conn.commit()

    async def _seed_req():
        return await store.create_permission_request(
            PermissionRequestCreate(
                user_id="u_req",
                user_name="申请人",
                service_id="svc1",
                tool_ids=["svc1:tool_a"],
                reason="测试",
            )
        )

    perm_req = asyncio.run(_seed_req())
    auditor_jwt = _make_rgone_jwt(rgone_secret, sub="aud_user", admin_role="auditor", hub_admin=False, scopes=[])
    emp_jwt = _make_rgone_jwt(rgone_secret, sub="u1", role="employee")
    aud_headers = {"Authorization": f"Bearer {auditor_jwt}"}
    emp_headers = {"Authorization": f"Bearer {emp_jwt}"}
    key_headers = {"X-API-Key": "test-admin-key-analytics"}

    with TestClient(app) as client:
        app.state.store = store
        if getattr(app.state, "config", None) is not None:
            monkeypatch.setattr(app.state.config, "admin_api_key", "test-admin-key-analytics")

        # 1. auditor 可只读访问 /logs、/audit-logs、/stats/usage 与两个新接口
        for path in (
            "/api/v1/logs",
            "/api/v1/audit-logs",
            "/api/v1/stats/usage",
            "/api/v1/stats/analytics?range=7d",
            "/api/v1/stats/users/u1/summary?range=30d",
        ):
            r = client.get(path, headers=aud_headers)
            assert r.status_code == 200, f"{path} failed: {r.status_code} {r.text}"

        # 2. auditor 仍被写接口与管理概览拒绝（403）
        assert client.get("/api/v1/dashboard/summary", headers=aud_headers).status_code == 403
        assert (
            client.post(
                f"/api/v1/admin/permission-requests/{perm_req.id}/review",
                json={"status": "approved", "reviewer": "aud_user", "comment": "越权"},
                headers=aud_headers,
            ).status_code
            == 403
        )

        # 3. 普通员工被拒绝（403），静态 Key 仍放行（200）
        assert client.get("/api/v1/stats/analytics", headers=emp_headers).status_code == 403
        assert client.get("/api/v1/stats/users/u1/summary", headers=emp_headers).status_code == 403
        assert client.get("/api/v1/stats/analytics", headers=key_headers).status_code == 200

        # 4. /stats/analytics today
        r_today = client.get("/api/v1/stats/analytics?range=today&limit=5", headers=aud_headers).json()
        assert r_today["range"] == "today"
        assert len(r_today["daily_trend"]) == 1
        assert r_today["daily_trend"][0]["date"] == now_sh.strftime("%Y-%m-%d")
        assert r_today["summary"]["total_calls"] == 7
        assert r_today["summary"]["success_calls"] == 3
        assert r_today["summary"]["failed_calls"] == 4
        assert r_today["summary"]["rejected_calls"] == 3
        assert r_today["summary"]["active_users"] == 6
        assert r_today["summary"]["active_tools"] == 1
        assert len(r_today["top_tools"][0]["top_users"]) == 5
        assert r_today["top_tools"][0]["top_users"][0] == {"user_id": "u1", "calls": 2}

        # 5. /stats/analytics 7d & 30d
        r_7d = client.get("/api/v1/stats/analytics?range=7d&limit=10", headers=aud_headers).json()
        assert len(r_7d["daily_trend"]) == 7
        assert r_7d["summary"]["total_calls"] == 12
        assert r_7d["summary"]["rejected_calls"] == 4
        assert r_7d["summary"]["failed_calls"] == 6
        assert r_7d["error_breakdown"][0]["status"] == "tool_error"
        assert r_7d["error_breakdown"][0]["count"] == 2
        assert r_7d["top_users"][0]["user_id"] == "u1"
        assert r_7d["top_users"][0]["total_calls"] == 7
        assert r_7d["top_users"][0]["distinct_tools"] == 6

        r_30d = client.get("/api/v1/stats/analytics?range=30d", headers=aud_headers).json()
        assert len(r_30d["daily_trend"]) == 30
        assert r_30d["summary"]["total_calls"] == 13

        # 6. /stats/users/{user_id}/summary 7d / 30d / 90d
        u_7d = client.get("/api/v1/stats/users/u1/summary?range=7d", headers=aud_headers).json()
        assert len(u_7d["daily_trend"]) == 7
        assert u_7d["summary"]["total_calls"] == 7
        assert u_7d["summary"]["success_calls"] == 5
        assert u_7d["summary"]["failed_calls"] == 2
        assert u_7d["summary"]["rejected_calls"] == 1
        assert u_7d["summary"]["high_risk_calls"] == 3
        assert u_7d["summary"]["distinct_tools"] == 6
        assert len(u_7d["summary"]["recent_ips"]) == 5
        assert "" not in u_7d["summary"]["recent_ips"]
        assert len(u_7d["recent_anomalies"]) == 2
        anomaly_keys = set(u_7d["recent_anomalies"][0].keys())
        assert anomaly_keys == {
            "id", "timestamp", "service_id", "tool_name", "risk_level",
            "result_status", "duration_ms", "user_question", "client_ip",
        }

        u_30d = client.get("/api/v1/stats/users/u1/summary?range=30d", headers=aud_headers).json()
        assert len(u_30d["daily_trend"]) == 30
        assert u_30d["summary"]["total_calls"] == 8
        assert u_30d["summary"]["high_risk_calls"] == 4

        u_90d = client.get("/api/v1/stats/users/u1/summary?range=90d", headers=aud_headers).json()
        assert len(u_90d["daily_trend"]) == 90
        assert u_90d["summary"]["total_calls"] == 9
        assert u_90d["summary"]["high_risk_calls"] == 5
