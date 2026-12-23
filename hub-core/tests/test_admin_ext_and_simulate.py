"""Step 1 单测：工具模拟工号调试、eval 元信息追踪、admin_extension 透出与 admin-ext 通用透传。"""

from __future__ import annotations

import asyncio
import base64
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from jose import jwt

from src.api import admin_ext as admin_ext_mod
from src.api import router as router_mod
from src.config import settings
from src.main import app
from src.registry.models import RegisteredTool, ServiceRegistration, ServiceStatus, ToolRiskLevel
from src.registry.store import RegistryStore


def _make_rgone_jwt(secret: str, *, sub: str, role: str = "admin", admin_role: str = "", scopes=None) -> str:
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
    if scopes is not None:
        claims["scopes"] = scopes
    return jwt.encode(claims, secret, algorithm="HS256")


def test_tool_test_simulate_emp_no_and_eval_meta(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_AUTO_SYNC_BUILTIN_SERVICES", "false")
    monkeypatch.setattr(settings, "admin_api_key", "test-admin-step1")
    db_file = tmp_path / "step1_sim.db"
    store = RegistryStore(db_path=str(db_file))
    asyncio.run(store.init_db())

    async def _seed():
        await store.register_service(
            ServiceRegistration(
                service_id="daas-biz",
                name="业务数据分析助手",
                endpoint_url="http://127.0.0.1:18080/mcp",
                version="1.0.2",
                runtime_mode="managed_process",
                admin_extension="daas-biz-policy",
            )
        )
        await store.save_tools(
            "daas-biz",
            [
                RegisteredTool(
                    id="daas-biz:list_tables",
                    service_id="daas-biz",
                    name="list_tables",
                    description="列出表",
                    risk_level=ToolRiskLevel.L0,
                )
            ],
        )

    asyncio.run(_seed())

    mock_ctx = {
        "user_id": "06701234",
        "name": "张三",
        "dept_code": "067001001",
        "dept_name": "城关支行",
        "role": "支行行长",
        "seclevel": 30,
        "is_active": True,
    }
    captured = {"headers": None, "calls": [], "is_error": False}

    async def _fake_resolve(emp_no: str):
        return mock_ctx if emp_no == "06701234" else None

    class _FakeTransport:
        def __init__(self, url: str, headers=None):
            captured["url"] = url
            captured["headers"] = dict(headers or {})

    class _FakeClient:
        def __init__(self, transport):
            self.transport = transport

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def call_tool(self, name: str, arguments: dict):
            captured["calls"].append((name, arguments))
            return SimpleNamespace(
                isError=captured["is_error"],
                content=[SimpleNamespace(text='{"ok": true, "tables": ["a.b"]}')],
            )

    monkeypatch.setattr(router_mod, "resolve_user_context", _fake_resolve)
    monkeypatch.setattr(router_mod, "StreamableHttpTransport", _FakeTransport)
    monkeypatch.setattr(router_mod, "Client", _FakeClient)

    headers = {"X-API-Key": "test-admin-step1"}
    with TestClient(app) as client:
        app.state.store = store
        if getattr(app.state, "config", None) is not None:
            monkeypatch.setattr(app.state.config, "admin_api_key", "test-admin-step1")

        # 0. 服务列表与详情透出 admin_extension
        svcs = client.get("/api/v1/services", headers=headers)
        assert svcs.status_code == 200
        assert svcs.json()[0]["admin_extension"] == "daas-biz-policy"
        svc_detail = client.get("/api/v1/services/daas-biz", headers=headers)
        assert svc_detail.status_code == 200
        assert svc_detail.json()["admin_extension"] == "daas-biz-policy"

        # 1. 模拟工号 + eval-runner + eval_meta
        resp = client.post(
            "/api/v1/tools/daas-biz:list_tables/test",
            headers=headers,
            json={
                "arguments": {"keyword": "dep"},
                "simulate_emp_no": "06701234",
                "caller_source": "eval-runner",
                "eval_meta": {"run_id": "run-01", "case_id": "c-09", "model": "deepseek"},
            },
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "success"
        assert body["is_error"] is False
        assert isinstance(body["duration_ms"], (int, float)) and body["duration_ms"] >= 0
        assert body["simulated_user_context"] == mock_ctx
        assert captured["headers"]["X-Hub-User-Id"] == "06701234"
        encoded_ctx = captured["headers"]["X-Hub-User-Context"]
        decoded_ctx = json.loads(base64.b64decode(encoded_ctx.removeprefix("base64:")).decode("utf-8"))
        assert decoded_ctx["dept_code"] == "067001001"

        # 2. 非法 caller_source 回退 admin-debugger，且 isError=True 透出 is_error=True
        captured["is_error"] = True
        resp_err = client.post(
            "/api/v1/tools/daas-biz:list_tables/test",
            headers=headers,
            json={
                "arguments": {"keyword": "bad"},
                "caller_source": "invalid source!",
            },
        )
        assert resp_err.status_code == 200
        assert resp_err.json()["status"] == "tool_error"
        assert resp_err.json()["is_error"] is True

    items, total = asyncio.run(store.list_invocation_logs(limit=10))
    assert total == 2
    by_status = {i.result_status: i for i in items}
    eval_log = by_status["success"]
    assert eval_log.client_id == "eval-runner(as:06701234)"
    assert eval_log.params_summary["_simulate_emp_no"] == "06701234"
    assert eval_log.params_summary["_eval_meta"]["run_id"] == "run-01"
    fallback_log = by_status["tool_error"]
    assert fallback_log.client_id == "admin-debugger"


def test_admin_ext_security_and_forwarding(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_AUTO_SYNC_BUILTIN_SERVICES", "false")
    rgone_secret = "step1-admin-ext-rgone-secret-key-2026"
    monkeypatch.setenv("HUB_RGONE_JWT_SECRET", rgone_secret)
    monkeypatch.setenv("HUB_TRUST_RGONE_ADMIN_JWT", "true")
    monkeypatch.setenv("HUB_INTERNAL_SERVICE_SECRET", "internal-sec-step1")
    monkeypatch.setattr(settings, "admin_api_key", "test-admin-step1")

    db_file = tmp_path / "step1_ext.db"
    store = RegistryStore(db_path=str(db_file))
    asyncio.run(store.init_db())

    async def _seed():
        await store.register_service(
            ServiceRegistration(
                service_id="daas-biz",
                name="业务数据分析助手",
                endpoint_url="http://127.0.0.1:18081/mcp",
                runtime_mode="managed_process",
            )
        )
        await store.register_service(
            ServiceRegistration(
                service_id="ext-remote",
                name="外部服务",
                endpoint_url="https://evil.example.com/mcp",
                runtime_mode="remote",
            )
        )

    asyncio.run(_seed())

    emp_map = {
        "06701234": {
            "user_id": "06701234",
            "name": "李四",
            "dept_code": "067001001",
            "dept_name": "城关支行",
            "role": "支行行长",
            "seclevel": 20,
            "is_active": True,
        },
        "06709999": {
            "user_id": "06709999",
            "name": "已离职",
            "dept_code": "067001001",
            "dept_name": "城关支行",
            "role": "员工",
            "seclevel": 0,
            "is_active": False,
        },
    }
    captured = {}

    async def _fake_resolve(emp_no: str):
        return emp_map.get(emp_no)

    class _FakeAsyncClient:
        def __init__(self, timeout=None, trust_env=None):
            captured["trust_env"] = trust_env

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, params=None, headers=None):
            captured["method"] = "GET"
            captured["url"] = url
            captured["params"] = list(params or [])
            captured["headers"] = dict(headers or {})
            return httpx.Response(200, json={"loaded": True, "business_acl": {}})

        async def post(self, url, params=None, json=None, content=None, headers=None):
            captured["method"] = "POST"
            captured["url"] = url
            captured["json"] = json
            captured["headers"] = dict(headers or {})
            return httpx.Response(200, json={"ok": True, "scope": "org"})

    monkeypatch.setattr(admin_ext_mod, "resolve_user_context", _fake_resolve)
    monkeypatch.setattr(admin_ext_mod.httpx, "AsyncClient", _FakeAsyncClient)

    auditor_jwt = _make_rgone_jwt(rgone_secret, sub="aud_01", admin_role="auditor", scopes=[])
    aud_headers = {"Authorization": f"Bearer {auditor_jwt}"}
    admin_headers = {"X-API-Key": "test-admin-step1"}

    with TestClient(app) as client:
        app.state.store = store
        if getattr(app.state, "config", None) is not None:
            monkeypatch.setattr(app.state.config, "admin_api_key", "test-admin-step1")
            monkeypatch.setattr(app.state.config, "internal_service_secret", "internal-sec-step1")

        # 1. 非法 subpath 拒绝 (400；使用 %2e%2e 避免客户端预先规范化)
        assert client.get("/api/v1/services/daas-biz/admin-ext/foo/%2e%2e/bar", headers=admin_headers).status_code == 400
        assert client.get("/api/v1/services/daas-biz/admin-ext/a$b", headers=admin_headers).status_code == 400
        assert client.get("/api/v1/services/daas-biz/admin-ext/http://x", headers=admin_headers).status_code == 400
        with pytest.raises(Exception):
            admin_ext_mod._validate_subpath("foo/../bar")

        # 2. 非受控外部服务 / 不存在服务拒绝
        assert client.get("/api/v1/services/ext-remote/admin-ext/rules", headers=admin_headers).status_code == 403
        assert client.get("/api/v1/services/missing/admin-ext/rules", headers=admin_headers).status_code == 404

        # 3. auditor 可读 rules 和 dry-run，写路径 403
        r_rules = client.get("/api/v1/services/daas-biz/admin-ext/rules", headers=aud_headers)
        assert r_rules.status_code == 200
        assert r_rules.json()["loaded"] is True
        assert captured["url"] == "http://127.0.0.1:18081/internal/admin/rules"
        assert captured["headers"]["X-Internal-Secret"] == "internal-sec-step1"
        assert captured["trust_env"] is False

        r_write = client.post(
            "/api/v1/services/daas-biz/admin-ext/rules/save",
            headers=aud_headers,
            json={"foo": "bar"},
        )
        assert r_write.status_code == 403

        # 4. dry-run 注入模拟工号画像并附带 resolved_employee
        r_dry = client.post(
            "/api/v1/services/daas-biz/admin-ext/dry-run",
            headers=aud_headers,
            json={"simulate_emp_no": "06701234", "sql": "SELECT 1"},
        )
        assert r_dry.status_code == 200
        data = r_dry.json()
        assert data["resolved_employee"]["user_id"] == "06701234"
        assert captured["url"] == "http://127.0.0.1:18081/internal/admin/dry-run"
        assert captured["headers"]["X-Hub-User-Id"] == "06701234"
        assert captured["headers"]["X-Hub-User-Context"].startswith("base64:")

        # 5. 已停用员工仍透出 resolved_employee 供管理员排查
        r_inactive = client.post(
            "/api/v1/services/daas-biz/admin-ext/dry-run",
            headers=aud_headers,
            json={"simulate_emp_no": "06709999"},
        )
        assert r_inactive.status_code == 200
        assert r_inactive.json()["resolved_employee"]["is_active"] is False
