"""Step 2 单测：调用审计按提问聚合（Trace 视图）接口与归并边界验证。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from jose import jwt

from src.config import settings
from src.main import app
from src.registry.store import RegistryStore, SHANGHAI_TZ


def _make_rgone_auditor_jwt(secret: str, sub: str = "aud_01") -> str:
    now = datetime.now(timezone.utc)
    return jwt.encode(
        {
            "sub": sub,
            "role": "admin",
            "admin_role": "auditor",
            "scopes": [],
            "iss": "rgone",
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(hours=1)).timestamp()),
        },
        secret,
        algorithm="HS256",
    )


def test_audit_log_traces_grouping_status_filter_and_pagination(tmp_path, monkeypatch):
    rgone_secret = "step2-trace-rgone-secret-key-2026"
    monkeypatch.setenv("HUB_AUTO_SYNC_BUILTIN_SERVICES", "false")
    monkeypatch.setenv("HUB_RGONE_JWT_SECRET", rgone_secret)
    monkeypatch.setenv("HUB_TRUST_RGONE_ADMIN_JWT", "true")
    monkeypatch.setattr(settings, "admin_api_key", "test-admin-step2")

    db_file = tmp_path / "traces.db"
    store = RegistryStore(db_path=str(db_file))
    asyncio.run(store.init_db())

    base_ts = datetime(2026, 12, 23, 10, 0, 0, tzinfo=SHANGHAI_TZ)

    def _row(
        log_id: str,
        offset_sec: int,
        user_id: str,
        service_id: str,
        tool_name: str,
        status: str,
        duration_ms: float,
        user_question: str,
    ):
        return (
            log_id,
            (base_ts + timedelta(seconds=offset_sec)).isoformat(),
            user_id,
            "dsh",
            service_id,
            tool_name,
            "{}",
            status,
            duration_ms,
            "10.0.0.1",
            "",
            "",
            user_question,
            "L1",
            128,
        )

    rows = [
        # Trace 1: 同一工号 + 同一提问（空白折叠差异），5 步间隔最大 270s (4m30s) <= 600s，全成功 -> success
        _row("t1-1", 0, "u1", "daas-biz", "list_tables", "success", 100.25, "统计本月   存款余额"),
        _row("t1-2", 60, "u1", "daas-biz", "describe_table", "success", 50.25, "统计本月 存款余额"),
        _row("t1-3", 330, "u1", "daas-biz", "execute_readonly_query", "success", 200.5, "统计本月 存款余额"),
        _row("t1-4", 400, "u1", "echarts-viz", "build_echarts_chart", "success", 80.0, "统计本月 存款余额"),
        _row("t1-5", 450, "u1", "daas-biz", "describe_table", "success", 20.0, "统计本月 存款余额"),
        # Trace 2: 与 Trace 1 同工号同提问，但间隔 700s > 600s -> 拆分成独立 Trace；首步失败末步成功 -> recovered
        _row("t2-1", 1150, "u1", "daas-biz", "execute_readonly_query", "tool_error", 30.0, "统计本月 存款余额"),
        _row("t2-2", 1180, "u1", "daas-biz", "execute_readonly_query", "success", 90.0, "统计本月 存款余额"),
        # Trace 3: 末步失败 -> failed
        _row("t3-1", 1200, "u2", "ticm-query", "query_bond", "success", 40.0, "查债券台账"),
        _row("t3-2", 1220, "u2", "ticm-query", "import_bond", "exception: timeout", 500.0, "查债券台账"),
        # Trace 4 & 5: user_question 为空，严禁合并，各自 1 步独立 Trace
        _row("s-1", 1300, "u1", "ruyicha", "company_info", "success", 15.0, ""),
        _row("s-2", 1305, "u1", "ruyicha", "company_info", "success", 15.0, "   "),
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
            rows,
        )
        conn.commit()

    aud_headers = {"Authorization": f"Bearer {_make_rgone_auditor_jwt(rgone_secret)}"}

    with TestClient(app) as client:
        app.state.store = store
        if getattr(app.state, "config", None) is not None:
            monkeypatch.setattr(app.state.config, "admin_api_key", "test-admin-step2")

        # 1. 全量查询（auditor 可读）
        r_all = client.get("/api/v1/audit-logs/traces?gap_seconds=600&limit=20&offset=0", headers=aud_headers)
        assert r_all.status_code == 200, r_all.text
        data = r_all.json()
        assert data["total"] == 5
        assert data["scan_truncated"] is False
        assert data["gap_seconds"] == 600
        items = data["items"]
        # 倒序：s-2, s-1, t3, t2, t1
        assert [it["trace_key"] for it in items] == [
            "single_s-2", "single_s-1", "tr_t3-1", "tr_t2-1", "tr_t1-1"
        ]

        t1 = items[4]
        assert t1["step_count"] == 5
        assert t1["failed_count"] == 0
        assert t1["overall_status"] == "success"
        assert t1["total_duration_ms"] == 451.0
        assert t1["services"] == ["daas-biz", "echarts-viz"]
        assert [s["id"] for s in t1["steps"]] == ["t1-1", "t1-2", "t1-3", "t1-4", "t1-5"]

        t2 = items[3]
        assert t2["step_count"] == 2
        assert t2["failed_count"] == 1
        assert t2["overall_status"] == "recovered"

        t3 = items[2]
        assert t3["step_count"] == 2
        assert t3["failed_count"] == 1
        assert t3["overall_status"] == "failed"

        # 2. 按 status="failed" 过滤：同时命中 failed 与 recovered，且保留完整兄弟步骤
        r_failed = client.get("/api/v1/audit-logs/traces?status=failed", headers=aud_headers).json()
        assert r_failed["total"] == 2
        assert {it["trace_key"] for it in r_failed["items"]} == {"tr_t3-1", "tr_t2-1"}
        for it in r_failed["items"]:
            assert it["step_count"] == 2

        # 3. 按 status="recovered" / "success" 过滤
        r_rec = client.get("/api/v1/audit-logs/traces?status=recovered", headers=aud_headers).json()
        assert [it["trace_key"] for it in r_rec["items"]] == ["tr_t2-1"]

        r_succ = client.get("/api/v1/audit-logs/traces?status=success", headers=aud_headers).json()
        assert r_succ["total"] == 3

        # 4. 按 tool_name 过滤：命中 t1 并完整保留 5 步
        r_tool = client.get("/api/v1/audit-logs/traces?tool_name=echarts_chart", headers=aud_headers).json()
        assert r_tool["total"] == 1
        assert r_tool["items"][0]["trace_key"] == "tr_t1-1"
        assert r_tool["items"][0]["step_count"] == 5

        # 5. 分页 limit / offset
        r_page = client.get("/api/v1/audit-logs/traces?limit=2&offset=2", headers=aud_headers).json()
        assert r_page["total"] == 5
        assert [it["trace_key"] for it in r_page["items"]] == ["tr_t3-1", "tr_t2-1"]

        # 6. scan_truncated 标志验证（直接调用 store 指定小 max_scan）
        page_trunc, _tot_trunc, truncated = asyncio.run(store.list_invocation_traces(max_scan=3))
        assert truncated is True
        assert len(page_trunc) >= 1
