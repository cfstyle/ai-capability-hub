# -*- coding: utf-8 -*-
"""审计日志东八区时间戳与按日/今日/本月统计兼容测试。"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

import pytest

from src.governance.audit import AuditLogger, SHANGHAI_TZ
from src.registry.models import ServiceRegistration
from src.registry.store import RegistryStore


@pytest.mark.anyio
async def test_audit_writes_shanghai_offset_and_cross_midnight_stats(tmp_path, caplog):
    db_path = tmp_path / "audit_tz.db"
    store = RegistryStore(db_path=str(db_path))
    await store.init_db()

    await store.register_service(
        ServiceRegistration(
            service_id="tz_svc",
            name="时区测试服务",
            version="1.0.0",
            endpoint_url="http://127.0.0.1:8099/mcp",
        )
    )

    # 1. 验证 AuditLogger 写入带 +08:00 偏移的 ISO 时间
    audit = AuditLogger("hub.audit.tz_test")
    with caplog.at_level(logging.INFO, logger="hub.audit.tz_test"):
        audit.log_tool_call(
            user_id="u_tz",
            client_id="cli",
            tool_name="tz_svc__ping",
            service_id="tz_svc",
            result_status="success",
            duration_ms=12.0,
        )
    logged = json.loads(caplog.records[-1].message)
    assert logged["timestamp"].endswith("+08:00")

    # 2. 验证 save_invocation_log 默认写入带 +08:00 偏移的 ISO 时间
    await store.save_invocation_log(
        {
            "user_id": "u_default_ts",
            "service_id": "tz_svc",
            "tool_name": "tz_svc__ping",
            "result_status": "success",
            "duration_ms": 5.0,
        }
    )
    saved_logs, _ = await store.list_invocation_logs(service_id="tz_svc")
    assert len(saved_logs) == 1
    assert saved_logs[0].timestamp.endswith("+08:00")

    # 3. 验证北京时间凌晨 01:00（对应 UTC 前一天 17:00）在历史 UTC(+00:00 / Z) 与新 +08:00 格式下均归入今天
    today_01_bj = datetime.now(SHANGHAI_TZ).replace(hour=1, minute=0, second=0, microsecond=0)
    today_str = today_01_bj.strftime("%Y-%m-%d")
    yesterday_str = (today_01_bj - timedelta(days=1)).strftime("%Y-%m-%d")

    utc_equiv = today_01_bj.astimezone(timezone.utc)
    ts_utc_offset = utc_equiv.isoformat()  # e.g. 2026-12-06T17:00:00+00:00
    ts_utc_z = utc_equiv.strftime("%Y-%m-%dT%H:%M:%SZ")  # e.g. 2026-12-06T17:00:00Z
    ts_bj_offset = today_01_bj.replace(minute=30).isoformat()  # e.g. 2026-12-07T01:30:00+08:00

    for idx, ts in enumerate((ts_utc_offset, ts_utc_z, ts_bj_offset)):
        await store.save_invocation_log(
            {
                "id": f"cross-{idx}",
                "timestamp": ts,
                "user_id": "u_cross_day",
                "service_id": "tz_svc",
                "tool_name": "tz_svc__ping",
                "result_status": "success",
                "duration_ms": 10.0,
            }
        )

    usage = await store.get_user_usage("u_cross_day")
    assert usage["total_calls"] == 3
    assert usage["today_calls"] == 3
    assert usage["month_calls"] == 3
    trend_by_day = {item["date"]: item["calls"] for item in usage["daily_trends"]}
    assert trend_by_day[today_str] == 3
    assert trend_by_day[yesterday_str] == 0

    overview = await store.get_portal_overview("u_cross_day")
    ov_by_day = {item.date: item.calls for item in overview.daily_trends}
    assert ov_by_day[today_str] == 4  # 含 u_default_ts 的 1 条 + u_cross_day 的 3 条
    assert ov_by_day[yesterday_str] == 0

    detail = await store.get_portal_capability_detail("tz_svc", "u_cross_day")
    assert detail is not None
    detail_by_day = {item.date: item.calls for item in detail.daily_trends}
    assert detail_by_day[today_str] == 4
    assert detail_by_day[yesterday_str] == 0
