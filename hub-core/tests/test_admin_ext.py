"""Step 3B 单测：hub-core admin-ext 写路径 RBAC 权限门控与 X-Admin-Operator 透传。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import httpx
from fastapi.testclient import TestClient
from jose import jwt

from src.api import admin_ext as admin_ext_mod
from src.config import settings
from src.main import app
from src.registry.models import ServiceRegistration
from src.registry.store import RegistryStore


def _make_rgone_jwt(secret: str, *, sub: str, role: str = "admin", admin_role: str = "") -> str:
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
    return jwt.encode(claims, secret, algorithm="HS256")


def test_admin_ext_write_routes_rbac_and_operator_header(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_AUTO_SYNC_BUILTIN_SERVICES", "false")
    monkeypatch.setenv("HUB_INTERNAL_SERVICE_SECRET", "int-sec-step3b")
    jwt_secret = "rgone-jwt-secret-step3b-0123456789abcdef"
    monkeypatch.setattr(settings, "rgone_jwt_secret", jwt_secret)
    monkeypatch.setattr(settings, "rgone_jwt_issuer", "rgone")
    monkeypatch.setattr(settings, "admin_api_key", "admin-key-step3b")

    db_file = tmp_path / "step3b_admin_ext.db"
    store = RegistryStore(db_path=str(db_file))
    asyncio.run(store.init_db())
    asyncio.run(
        store.register_service(
            ServiceRegistration(
                service_id="daas-biz",
                name="业务数据分析助手",
                endpoint_url="http://127.0.0.1:18090/mcp",
                version="1.0.3",
                runtime_mode="managed_process",
                admin_extension="daas-biz-policy",
            )
        )
    )

    captured_requests: list[dict] = []

    class _FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, params=None, json=None, content=None, headers=None):
            captured_requests.append(
                {
                    "method": "POST",
                    "url": url,
                    "json": json,
                    "headers": dict(headers or {}),
                }
            )
            return httpx.Response(200, json={"ok": True, "valid": True})

    monkeypatch.setattr(admin_ext_mod.httpx, "AsyncClient", _FakeAsyncClient)

    auditor_token = _make_rgone_jwt(jwt_secret, sub="auditor_li", role="admin", admin_role="auditor")
    super_admin_token = _make_rgone_jwt(jwt_secret, sub="super_chen", role="admin", admin_role="super_admin")

    with TestClient(app) as client:
        app.state.store = store
        if getattr(app.state, "config", None) is not None:
            monkeypatch.setattr(app.state.config, "rgone_jwt_secret", jwt_secret)
            monkeypatch.setattr(app.state.config, "rgone_jwt_issuer", "rgone")
            monkeypatch.setattr(app.state.config, "admin_api_key", "admin-key-step3b")

        # 1. auditor 可只读调用 POST /admin-ext/rules/acl/validate
        val_resp = client.post(
            "/api/v1/services/daas-biz/admin-ext/rules/acl/validate",
            headers={"Authorization": f"Bearer {auditor_token}"},
            json={"business_acl": {"scope_rules": {"bank": {}, "org": {}, "self": {}}}},
        )
        assert val_resp.status_code == 200, val_resp.text
        assert captured_requests[-1]["url"].endswith("/internal/admin/rules/acl/validate")
        assert captured_requests[-1]["headers"].get("X-Internal-Secret") == "int-sec-step3b"

        # 2. auditor 调用写路径 rules/acl 与 rules/rollback 必须 403 拒绝
        before_count = len(captured_requests)
        denied_save = client.post(
            "/api/v1/services/daas-biz/admin-ext/rules/acl",
            headers={"Authorization": f"Bearer {auditor_token}"},
            json={"business_acl": {}},
        )
        assert denied_save.status_code == 403, denied_save.text

        denied_rollback = client.post(
            "/api/v1/services/daas-biz/admin-ext/rules/rollback",
            headers={"Authorization": f"Bearer {auditor_token}"},
            json={"backup_id": "business_acl.20261223_120000_abcdef.json.bak"},
        )
        assert denied_rollback.status_code == 403, denied_rollback.text
        assert len(captured_requests) == before_count

        # 3. super_admin 调用写路径 rules/acl 成功并透传 X-Admin-Operator
        ok_save = client.post(
            "/api/v1/services/daas-biz/admin-ext/rules/acl",
            headers={"Authorization": f"Bearer {super_admin_token}"},
            json={"business_acl": {"scope_rules": {"bank": {}, "org": {}, "self": {}}}, "comment": "test"},
        )
        assert ok_save.status_code == 200, ok_save.text
        last_req = captured_requests[-1]
        assert last_req["url"].endswith("/internal/admin/rules/acl")
        assert last_req["headers"].get("X-Internal-Secret") == "int-sec-step3b"
        assert last_req["headers"].get("X-Admin-Operator") == "super_chen"

        # 4. super_admin 调用写路径 rules/rollback 成功并透传 X-Admin-Operator
        ok_rb = client.post(
            "/api/v1/services/daas-biz/admin-ext/rules/rollback",
            headers={"Authorization": f"Bearer {super_admin_token}"},
            json={"backup_id": "business_acl.20261223_120000_abcdef.json.bak"},
        )
        assert ok_rb.status_code == 200, ok_rb.text
        assert captured_requests[-1]["headers"].get("X-Admin-Operator") == "super_chen"
