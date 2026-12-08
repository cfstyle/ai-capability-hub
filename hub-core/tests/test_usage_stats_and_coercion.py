"""通用 JSON 字符串参数解包、调用统计聚合与审计失败筛选单测"""

import asyncio
import os
import pytest
from fastapi.testclient import TestClient

from src.gateway.aggregator import coerce_tool_arguments
from src.main import app
from src.registry.store import RegistryStore, _shanghai_now_iso


def test_coerce_tool_arguments_respects_schema_guardrails():
    schema = {
        "type": "object",
        "properties": {
            "items": {"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}]},
            "filters": {"type": "object"},
            "sql_template": {"type": "string"},
            "hybrid": {"anyOf": [{"type": "array"}, {"type": "string"}, {"type": "null"}]},
        },
    }
    args = {
        "items": '["a", "b"]',
        "filters": '{"branch": "总行"}',
        "sql_template": '{"select": "keep_as_string"}',
        "hybrid": '["stay_str_for_tool"]',
    }
    res = coerce_tool_arguments(dict(args), schema)
    assert res["items"] == ["a", "b"]
    assert res["filters"] == {"branch": "总行"}
    assert res["sql_template"] == '{"select": "keep_as_string"}'
    assert res["hybrid"] == '["stay_str_for_tool"]'

    # 非法 JSON 字符串原样放行不报错
    bad = coerce_tool_arguments({"items": "[not valid json"}, schema)
    assert bad["items"] == "[not valid json"


def test_usage_stats_and_audit_failed_filter(tmp_path, monkeypatch):
    db_file = tmp_path / "stats_test.db"
    store = RegistryStore(db_path=str(db_file))
    asyncio.run(store.init_db())

    now_iso = _shanghai_now_iso()
    rows = [
        ("log-1", now_iso, "06700956", "dsh", "ticm", "ticm_query", "{}", "success", 120.0, "", "t1", ""),
        ("log-2", now_iso, "06700956", "dsh", "ticm", "ticm_query", "{}", "error", 80.0, "", "t2", ""),
        ("log-3", now_iso, "06700957", "dsh", "ticm", "ticm_trade", "{}", "denied", 10.0, "", "t3", ""),
        ("log-4", now_iso, "06700956", "dsh", "echarts-viz", "build_echarts_chart", "{}", "success", 40.0, "", "t4", ""),
    ]
    with store._get_connection() as conn:
        conn.executemany(
            """
            INSERT INTO invocation_logs (
                id, timestamp, user_id, client_id, service_id, tool_name,
                params_summary, result_status, duration_ms, client_ip, trace_id, response_summary
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.commit()

    from src.config import settings
    monkeypatch.setattr(settings, "admin_api_key", "test-admin-secret")

    with TestClient(app) as client:
        app.state.store = store
        if getattr(app.state, "config", None) is not None:
            monkeypatch.setattr(app.state.config, "admin_api_key", "test-admin-secret")

        # 需管理员鉴权
        r_unauth = client.get("/api/v1/stats/usage")
        assert r_unauth.status_code in (401, 403)

        headers = {"X-API-Key": "test-admin-secret"}
        r_stats = client.get("/api/v1/stats/usage?days=30", headers=headers)
        assert r_stats.status_code == 200, r_stats.text
        body = r_stats.json()
        assert body["days"] == 30
        assert body["by_service"]["ticm"]["total_calls"] == 3
        assert body["by_service"]["ticm"]["success_calls"] == 1
        assert body["by_service"]["ticm"]["failed_calls"] == 2
        assert body["by_service"]["ticm"]["success_rate"] == 33.3
        assert body["by_service"]["ticm"]["avg_latency_ms"] == 70.0
        assert body["by_tool"]["ticm:ticm_query"]["total_calls"] == 2
        assert body["by_tool"]["ticm:ticm_query"]["failed_calls"] == 1
        assert body["by_tool"]["echarts-viz:build_echarts_chart"]["success_rate"] == 100.0

        # status=failed 过滤所有非 success
        r_failed = client.get("/api/v1/audit-logs?status=failed", headers=headers)
        assert r_failed.status_code == 200
        assert r_failed.json()["total"] == 2
        statuses = {item["result_status"] for item in r_failed.json()["items"]}
        assert statuses == {"error", "denied"}

        # 精确状态过滤仍保持精确匹配
        r_err = client.get("/api/v1/audit-logs?status=error", headers=headers)
        assert r_err.status_code == 200
        assert r_err.json()["total"] == 1
        assert r_err.json()["items"][0]["result_status"] == "error"
