# -*- coding: utf-8 -*-
"""权限二次管控、按员工查权限、Webhook 通知、UTC-Z 时区统一、user_question 留痕与凭据重确认测试。"""

from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace
from urllib.parse import quote

import httpx
import pytest
from fastapi.testclient import TestClient

from src.governance.auth import TokenPayload, create_access_token, current_user_cv, current_user_question_cv
from src.governance.middleware import GovernanceMiddleware
from src.main import build_app
from src.registry.models import (
    CredentialFieldSchema,
    CredentialFieldType,
    CredentialTrustUpdate,
    PermissionRequestStatus,
    RegisteredTool,
    ServiceCredentialSchema,
    ServiceRegistration,
    ServiceStatus,
    ToolRiskLevel,
)
from src.registry.store import RegistryStore

ADMIN_KEY = "test-admin-key-enh"
ADMIN_HEADERS = {"X-Admin-Key": ADMIN_KEY}


@pytest.fixture
def enh_client(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_DATABASE_URL", f"sqlite:///{(tmp_path / 'enh.db').as_posix()}")
    monkeypatch.setenv("HUB_ENV", "development")
    monkeypatch.setenv("HUB_ADMIN_API_KEY", ADMIN_KEY)
    monkeypatch.setenv("HUB_UPSTREAM_SERVICES", "[]")
    monkeypatch.setenv("HUB_AUTO_SYNC_BUILTIN_SERVICES", "false")
    monkeypatch.setenv("HUB_RGONE_JWT_SECRET", "rgone-enh-secret-123456")
    monkeypatch.setenv("HUB_MCP_JWT_SECRET", "mcp-enh-secret-654321")
    with TestClient(build_app()) as client:
        yield client


def _seed_service_with_tools(client: TestClient) -> None:
    store: RegistryStore = client.app.state.store

    async def _seed():
        await store.register_service(
            ServiceRegistration(
                service_id="hr_svc",
                name="HR 绩效服务",
                version="1.0.0",
                endpoint_url="http://127.0.0.1:9101/mcp",
                credential_schema=ServiceCredentialSchema(
                    enabled=True,
                    fields=[
                        CredentialFieldSchema(
                            field_name="token",
                            label="Token",
                            field_type=CredentialFieldType.PASSWORD,
                            required=True,
                        )
                    ],
                ),
            )
        )
        await store.update_service_status("hr_svc", ServiceStatus.ACTIVE)
        await store.save_tools(
            "hr_svc",
            [
                RegisteredTool(
                    id="hr_svc__ping",
                    service_id="hr_svc",
                    name="ping",
                    description="健康检查",
                    risk_level=ToolRiskLevel.L0,
                ),
                RegisteredTool(
                    id="hr_svc__query_perf",
                    service_id="hr_svc",
                    name="query_perf",
                    description="查绩效",
                    risk_level=ToolRiskLevel.L1,
                ),
                RegisteredTool(
                    id="hr_svc__export_salary",
                    service_id="hr_svc",
                    name="export_salary",
                    description="导出薪酬",
                    risk_level=ToolRiskLevel.L2,
                ),
            ],
        )
        await store.register_service(
            ServiceRegistration(
                service_id="open_svc",
                name="公共查询服务",
                version="1.0.0",
                endpoint_url="http://127.0.0.1:9102/mcp",
            )
        )
        await store.update_service_status("open_svc", ServiceStatus.ACTIVE)

    asyncio.run(_seed())


def test_admin_grants_crud_user_permissions_and_utc_z(enh_client: TestClient) -> None:
    _seed_service_with_tools(enh_client)

    # 1. 管理员按 service_id 直接授予非 L0 工具
    resp = enh_client.post(
        "/api/v1/admin/grants",
        headers=ADMIN_HEADERS,
        json={"user_id": "emp001", "service_id": "hr_svc", "reason": "绩效核算专员"},
    )
    assert resp.status_code == 200, resp.text
    created_grants = resp.json()
    assert len(created_grants) == 2
    assert {g["tool_id"] for g in created_grants} == {"hr_svc__query_perf", "hr_svc__export_salary"}
    for g in created_grants:
        assert g["created_at"].endswith("Z")
        assert g["reason"] == "绩效核算专员"

    # 幂等重复授权不报错
    resp_idem = enh_client.post(
        "/api/v1/admin/grants",
        headers=ADMIN_HEADERS,
        json={"user_id": "emp001", "tool_ids": ["hr_svc__query_perf"], "reason": "复核更新"},
    )
    assert resp_idem.status_code == 200

    # 2. 分页查询 /api/v1/admin/grants
    list_resp = enh_client.get(
        "/api/v1/admin/grants",
        headers=ADMIN_HEADERS,
        params={"user_id": "emp001", "service_id": "hr_svc", "keyword": "query_perf", "limit": 10, "offset": 0},
    )
    assert list_resp.status_code == 200
    body = list_resp.json()
    assert body["total"] == 1
    assert body["items"][0]["tool_id"] == "hr_svc__query_perf"
    assert body["items"][0]["created_at"].endswith("Z")
    grant_id_to_delete = body["items"][0]["id"]

    # 3. 员工权限聚合视图
    perm_resp = enh_client.get("/api/v1/admin/users/emp001/permissions", headers=ADMIN_HEADERS)
    assert perm_resp.status_code == 200
    perm_data = perm_resp.json()
    assert perm_data["user_id"] == "emp001"
    hr_group = next(s for s in perm_data["services"] if s["service_id"] == "hr_svc")
    by_tool = {t["tool_id"]: t for t in hr_group["tools"]}
    assert by_tool["hr_svc__ping"]["status"] == "auto_l0"
    assert by_tool["hr_svc__query_perf"]["status"] == "granted"
    assert by_tool["hr_svc__query_perf"]["grant_id"] == grant_id_to_delete
    assert by_tool["hr_svc__export_salary"]["status"] == "granted"

    # 4. 按 grant_id 撤销 + 按 user_id+tool_id 撤销
    del1 = enh_client.delete(f"/api/v1/admin/grants/{grant_id_to_delete}", headers=ADMIN_HEADERS)
    assert del1.status_code == 200
    assert del1.json()["revoked"] is True

    del2 = enh_client.delete(
        "/api/v1/admin/grants",
        headers=ADMIN_HEADERS,
        params={"user_id": "emp001", "tool_id": "hr_svc__export_salary"},
    )
    assert del2.status_code == 200
    assert del2.json()["revoked"] is True

    perm_after = enh_client.get("/api/v1/admin/users/emp001/permissions", headers=ADMIN_HEADERS).json()
    hr_after = next(s for s in perm_after["services"] if s["service_id"] == "hr_svc")
    by_tool_after = {t["tool_id"]: t for t in hr_after["tools"]}
    assert by_tool_after["hr_svc__query_perf"]["status"] == "not_granted"
    assert by_tool_after["hr_svc__export_salary"]["status"] == "not_granted"

    # 5. 验证 SQLite naive CURRENT_TIMESTAMP 也会被标准化为带 Z 的 UTC ISO
    store: RegistryStore = enh_client.app.state.store
    with store._get_connection() as conn:
        conn.execute("UPDATE services SET created_at = '2026-12-09 06:40:00', updated_at = '2026-12-09 06:40:00' WHERE id = 'hr_svc'")
        conn.commit()
    svc_resp = enh_client.get("/api/v1/services/hr_svc", headers=ADMIN_HEADERS)
    assert svc_resp.status_code == 200
    svc_json = svc_resp.json()
    assert svc_json["created_at"] == "2026-12-09T06:40:00Z"
    assert svc_json["updated_at"] == "2026-12-09T06:40:00Z"


def test_needs_credential_reconfirm_lifecycle(enh_client: TestClient) -> None:
    _seed_service_with_tools(enh_client)

    # 未声明 credential_schema 的服务始终为 False
    open_svc = enh_client.get("/api/v1/services/open_svc", headers=ADMIN_HEADERS).json()
    assert open_svc["needs_credential_reconfirm"] is False

    # 声明了 credential_schema 且未确认可信 -> True
    hr_svc = enh_client.get("/api/v1/services/hr_svc", headers=ADMIN_HEADERS).json()
    assert hr_svc["needs_credential_reconfirm"] is True

    # 管理员确认可信后 -> False
    trust_resp = enh_client.post(
        "/api/v1/services/hr_svc/credential-trust",
        headers=ADMIN_HEADERS,
        json={"trusted": True},
    )
    assert trust_resp.status_code == 200
    assert trust_resp.json()["needs_credential_reconfirm"] is False

    # 版本变更后 -> 重新变为 True
    store: RegistryStore = enh_client.app.state.store
    with store._get_connection() as conn:
        conn.execute("UPDATE services SET version = '1.0.1' WHERE id = 'hr_svc'")
        conn.commit()
    hr_updated = enh_client.get("/api/v1/services/hr_svc", headers=ADMIN_HEADERS).json()
    assert hr_updated["needs_credential_reconfirm"] is True


def test_permission_webhook_nonblocking_on_create_and_review(enh_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_service_with_tools(enh_client)
    captured_events: list[dict] = []

    async def _fake_post_webhook(url: str, api_key: str, payload: dict) -> None:
        captured_events.append({"url": url, "api_key": api_key, "payload": payload})

    monkeypatch.setenv("RGONE_NOTIFY_WEBHOOK_URL", "http://rgone.local/api/v1/internal/mcp-notify")
    monkeypatch.setenv("RGONE_NOTIFY_API_KEY", "notify-secret-1")
    monkeypatch.setattr("src.governance.notify._post_webhook", _fake_post_webhook)

    user_token = create_access_token(
        user_id="emp002",
        client_id="portal",
        scopes=["hub:services:read", "hub:tools:call"],
    )
    create_resp = enh_client.post(
        "/api/v1/portal/permission-requests",
        headers={"Authorization": f"Bearer {user_token}"},
        json={
            "user_name": "张三",
            "service_id": "hr_svc",
            "tool_ids": ["hr_svc__query_perf"],
            "reason": "查看部门季度绩效",
        },
    )
    assert create_resp.status_code == 200, create_resp.text
    import time
    for _ in range(100):
        if len(captured_events) >= 1:
            break
        time.sleep(0.01)
    req_data = create_resp.json()
    assert req_data["created_at"].endswith("Z")
    assert len(captured_events) == 1
    assert captured_events[0]["payload"]["event"] == "permission_requested"
    assert captured_events[0]["payload"]["request_id"] == req_data["id"]
    assert captured_events[0]["payload"]["status"] == "pending"

    # 分页接口兼容
    list_req_resp = enh_client.get(
        "/api/v1/admin/permission-requests",
        headers=ADMIN_HEADERS,
        params={"limit": 10, "offset": 0},
    )
    assert list_req_resp.status_code == 200
    assert len(list_req_resp.json()) == 1

    # 审批并触发 permission_reviewed
    review_resp = enh_client.post(
        f"/api/v1/admin/permission-requests/{req_data['id']}/review",
        headers=ADMIN_HEADERS,
        json={"status": "approved", "reviewer": "admin_li", "comment": "同意开通"},
    )
    assert review_resp.status_code == 200, review_resp.text
    # dispatch_permission_notify 使用 loop.create_task 非阻塞回调，给事件循环短暂调度窗口
    for _ in range(100):
        if len(captured_events) >= 2:
            break
        time.sleep(0.01)
    assert len(captured_events) == 2
    assert captured_events[1]["payload"]["event"] == "permission_reviewed"
    assert captured_events[1]["payload"]["status"] == "approved"
    # 审批接口强制以鉴权身份（静态 admin key 默认 "admin"）覆盖 body.reviewer 防伪造
    assert captured_events[1]["payload"]["reviewer"] == "admin"
    assert captured_events[1]["payload"]["review_comment"] == "同意开通"


@pytest.mark.anyio
async def test_user_question_capture_and_logs_filter(tmp_path) -> None:
    db_path = tmp_path / "uq.db"
    store = RegistryStore(db_path=str(db_path))
    await store.init_db()
    await store.register_service(
        ServiceRegistration(
            service_id="daas_svc",
            name="DAAS",
            version="1.0.0",
            endpoint_url="http://127.0.0.1:9200/mcp",
        )
    )
    await store.update_service_status("daas_svc", ServiceStatus.ACTIVE)
    await store.save_tools(
        "daas_svc",
        [
            RegisteredTool(
                id="daas_svc__query",
                service_id="daas_svc",
                name="query",
                risk_level=ToolRiskLevel.L0,
            )
        ],
    )

    mw = GovernanceMiddleware(store=store)
    user = TokenPayload(sub="emp_uq", client_id="rgone", scopes=["hub:tools:call"])

    async def _call_next(_ctx):
        return {"ok": True}

    # 1. Header base64: 优先提取
    b64_q = "base64:" + base64.b64encode("今年一季度全行绩效总额是多少？".encode("utf-8")).decode("ascii")
    ctx1 = SimpleNamespace(
        message=SimpleNamespace(name="daas_svc__query", arguments={"user_question": "fallback"}),
        fastmcp_context=SimpleNamespace(
            request_context=SimpleNamespace(request=SimpleNamespace(headers={"x-hub-user-question": b64_q}))
        ),
    )
    tok_u = current_user_cv.set(user)
    try:
        await mw.on_call_tool(ctx1, _call_next)
    finally:
        current_user_cv.reset(tok_u)

    # 2. Header 为空时兜底 arguments.user_question 并截断至 1000 字符
    long_q = "问" * 1200
    ctx2 = SimpleNamespace(
        message=SimpleNamespace(name="daas_svc__query", arguments={"user_question": long_q}),
        fastmcp_context=None,
    )
    tok_u = current_user_cv.set(user)
    tok_q = current_user_question_cv.set("")
    try:
        await mw.on_call_tool(ctx2, _call_next)
    finally:
        current_user_question_cv.reset(tok_q)
        current_user_cv.reset(tok_u)

    items, total = await store.list_invocation_logs(question_keyword="一季度全行绩效")
    assert total == 1
    assert items[0].user_question == "今年一季度全行绩效总额是多少？"

    all_items, all_total = await store.list_invocation_logs()
    assert all_total == 2
    assert any(len(it.user_question) == 1000 for it in all_items)

    # 3. Header 与 user_question 均为空时，兜底提取 arguments.query / keyword
    ctx3 = SimpleNamespace(
        message=SimpleNamespace(name="daas_svc__query", arguments={"query": "查一下存贷款余额"}),
        fastmcp_context=None,
    )
    tok_u = current_user_cv.set(user)
    tok_q = current_user_question_cv.set("")
    try:
        await mw.on_call_tool(ctx3, _call_next)
    finally:
        current_user_question_cv.reset(tok_q)
        current_user_cv.reset(tok_u)

    fb_items, fb_total = await store.list_invocation_logs(question_keyword="存贷款余额")
    assert fb_total == 1
    assert fb_items[0].user_question == "查一下存贷款余额"


def test_audit_logs_user_id_single_and_multi_filter(enh_client: TestClient) -> None:
    store: RegistryStore = enh_client.app.state.store

    async def _seed_logs():
        for idx, uid in enumerate(("emp_001", "emp_002", "emp_003"), start=1):
            await store.save_invocation_log(
                {
                    "id": f"log-uid-{idx}",
                    "user_id": uid,
                    "service_id": "hr_svc",
                    "tool_name": "hr_svc__query_perf",
                    "result_status": "success",
                    "duration_ms": 10.0,
                    "user_question": f"问题{idx}",
                }
            )

    asyncio.run(_seed_logs())

    # 单工号筛选
    r1 = enh_client.get("/api/v1/audit-logs", headers=ADMIN_HEADERS, params={"user_id": "emp_001"})
    assert r1.status_code == 200
    assert r1.json()["total"] == 1
    assert r1.json()["items"][0]["user_id"] == "emp_001"

    # 逗号多工号筛选
    r2 = enh_client.get("/api/v1/audit-logs", headers=ADMIN_HEADERS, params={"user_id": "emp_001, emp_003"})
    assert r2.status_code == 200
    assert r2.json()["total"] == 2
    assert {item["user_id"] for item in r2.json()["items"]} == {"emp_001", "emp_003"}


def test_webhook_secret_fallback_and_error_logging(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    import logging
    from datetime import datetime, timezone
    from src.governance import notify
    from src.registry.models import PermissionRequest

    monkeypatch.delenv("RGONE_NOTIFY_API_KEY", raising=False)
    monkeypatch.setenv("HUB_INTERNAL_SERVICE_SECRET", "internal-sec-xyz")
    monkeypatch.setenv("HUB_ADMIN_API_KEY", "admin-sec-fallback")
    monkeypatch.setenv("RGONE_NOTIFY_WEBHOOK_URL", "http://rgone.local/notify")

    seen_headers: list[dict] = []

    class _FakeResp:
        status_code = 500
        text = "Internal Server Error: invalid payload detail"

    class _FakeClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def post(self, _url, json=None, headers=None):
            seen_headers.append(headers or {})
            return _FakeResp()

    monkeypatch.setattr("src.governance.notify.httpx.AsyncClient", _FakeClient)

    req = PermissionRequest(
        id="req_test_1",
        user_id="emp_1",
        service_id="hr_svc",
        tool_ids=["hr_svc__query_perf"],
        tool_names=["query_perf"],
        reason="test",
        status=PermissionRequestStatus.PENDING,
        created_at=datetime.now(timezone.utc),
    )

    async def _run():
        task = notify.dispatch_permission_notify("permission_requested", req)
        assert task is not None
        await task

    with caplog.at_level(logging.ERROR, logger="src.governance.notify"):
        asyncio.run(_run())

    assert seen_headers[0]["X-Internal-Api-Key"] == "internal-sec-xyz"
    assert any(
        rec.levelno == logging.ERROR and "500" in rec.message and "Internal Server Error" in rec.message
        for rec in caplog.records
    )


def test_ungranted_new_tools_and_disable_switch(enh_client: TestClient) -> None:
    _seed_service_with_tools(enh_client)
    store: RegistryStore = enh_client.app.state.store

    # 老用户先获批 L1 工具 hr_svc__query_perf
    asyncio.run(store.grant_tools("emp_old", ["hr_svc__query_perf"], granted_by="admin"))

    user_token = create_access_token(
        user_id="emp_old",
        client_id="portal",
        scopes=["hub:services:read", "hub:tools:call"],
    )
    auth_hdr = {"Authorization": f"Bearer {user_token}"}

    # 1. 门户能力卡片与“我的 MCP”均应返回 has_new_tools=True 与未获批的 L2 工具 hr_svc__export_salary
    caps = enh_client.get("/api/v1/portal/capabilities", headers=auth_hdr).json()
    hr_cap = next(c for c in caps if c["id"] == "hr_svc")
    assert hr_cap["has_new_tools"] is True
    assert hr_cap["ungranted_tool_count"] == 1
    assert hr_cap["ungranted_tools"] == ["export_salary"]
    assert hr_cap["ungranted_tool_ids"] == ["hr_svc__export_salary"]

    my_mcps = enh_client.get("/api/v1/portal/my-mcps", headers=auth_hdr).json()
    hr_mcp = next(m for m in my_mcps if m["service_id"] == "hr_svc")
    assert hr_mcp["has_new_tools"] is True
    assert hr_mcp["ungranted_tool_count"] == 1
    assert hr_mcp["ungranted_tools"] == ["export_salary"]
    assert hr_mcp["ungranted_tool_ids"] == ["hr_svc__export_salary"]

    # 2. 在 has_new_tools=True 状态下关闭个人服务开关应正常生效
    toggle_resp = enh_client.put(
        "/api/v1/portal/my-mcps/hr_svc/toggle",
        headers=auth_hdr,
        json={"enabled": False},
    )
    assert toggle_resp.status_code == 200
    my_mcps_after = enh_client.get("/api/v1/portal/my-mcps", headers=auth_hdr).json()
    hr_after = next(m for m in my_mcps_after if m["service_id"] == "hr_svc")
    assert hr_after["user_enabled"] is False
    assert hr_after["effective_enabled"] is False
    assert hr_after["has_new_tools"] is True
