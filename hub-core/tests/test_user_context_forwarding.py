# -*- coding: utf-8 -*-
"""员工组织画像（X-Hub-User-Context）解析、缓存、熔断、边界隔离与联动单测。"""

from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastmcp.server.middleware.middleware import MiddlewareContext
from fastmcp.server.providers.proxy import FastMCPProxy
from mcp import types as mt

from src.api.router import api_router
from src.config import load_config
from src.gateway.aggregator import HubAggregator
from src.governance.auth import (
    ADMIN_SCOPES,
    TokenPayload,
    create_access_token,
    current_user_context_cv,
    current_user_cv,
    get_current_user_context,
)
from src.governance.transport import _is_trusted_internal_endpoint
from src.governance.user_context import (
    _derive_rgone_base_url,
    clear_user_context_cache,
    invalidate_user_context,
    resolve_user_context,
)
from src.registry.models import RegisteredTool, ServiceRegistration, ServiceStatus, ToolRiskLevel
from src.registry.store import RegistryStore


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def _clean_uctx_state(monkeypatch: pytest.MonkeyPatch):
    clear_user_context_cache()
    load_config.cache_clear()
    yield
    clear_user_context_cache()
    load_config.cache_clear()


def test_derive_rgone_base_url_and_empty_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RGONE_NOTIFY_WEBHOOK_URL", "http://backend:8000/api/v1/internal/mcp-notify")
    assert _derive_rgone_base_url() == "http://backend:8000"

    monkeypatch.setenv("RGONE_NOTIFY_WEBHOOK_URL", "https://portal.corp.local/rgone/api/v1/internal/mcp-notify")
    assert _derive_rgone_base_url() == "https://portal.corp.local/rgone"

    monkeypatch.setenv("RGONE_NOTIFY_WEBHOOK_URL", "https://portal.corp.local/rgone/api/v1")
    assert _derive_rgone_base_url() == "https://portal.corp.local/rgone"

    monkeypatch.setenv("RGONE_NOTIFY_WEBHOOK_URL", "http://rgone.local/notify")
    assert _derive_rgone_base_url() == "http://rgone.local"

    # 显式置空串不得回落到 .env 缓存值
    monkeypatch.setenv("RGONE_NOTIFY_WEBHOOK_URL", "")
    assert _derive_rgone_base_url() == ""


@pytest.mark.anyio
async def test_resolve_zero_network_when_unconfigured_or_invalid_emp(monkeypatch: pytest.MonkeyPatch) -> None:
    called = 0

    def _handler(_req: httpx.Request) -> httpx.Response:
        nonlocal called
        called += 1
        return httpx.Response(200, json={"user_id": "u1"})

    transport = httpx.MockTransport(_handler)

    # 1. 缺少 URL
    monkeypatch.setenv("RGONE_NOTIFY_WEBHOOK_URL", "")
    monkeypatch.setenv("HUB_INTERNAL_SERVICE_SECRET", "sec-1")
    assert await resolve_user_context("06700956", transport=transport) is None
    assert called == 0

    # 2. 缺少 Secret
    monkeypatch.setenv("RGONE_NOTIFY_WEBHOOK_URL", "http://backend:8000/api/v1/internal/mcp-notify")
    monkeypatch.setenv("HUB_INTERNAL_SERVICE_SECRET", "")
    assert await resolve_user_context("06700956", transport=transport) is None
    assert called == 0

    # 3. 无效工号 / guest / 路径穿越字符
    monkeypatch.setenv("HUB_INTERNAL_SERVICE_SECRET", "sec-1")
    for bad_emp in ("", "   ", "guest", "GUEST", ".", "..", "a/b", "a\\b", "u\n1"):
        assert await resolve_user_context(bad_emp, transport=transport) is None
    assert called == 0


@pytest.mark.anyio
async def test_resolve_success_ttl_normalization_concurrency_and_generation_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RGONE_NOTIFY_WEBHOOK_URL", "https://host/rgone/api/v1/internal/mcp-notify")
    monkeypatch.setenv("HUB_INTERNAL_SERVICE_SECRET", "sec-xyz")

    fake_now = [1000.0]
    monkeypatch.setattr("src.governance.user_context._monotonic", lambda: fake_now[0])

    requests_seen: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(request)
        return httpx.Response(
            200,
            json={
                "user_id": " 06700956 ",
                "name": " 张三 ",
                "dept_code": " D001 ",
                "dept_name": " 金融科技部 ",
                "role": " employee ",
                "seclevel": 30,
                "is_active": "true",
                "extra_ignored": "secret_stuff",
            },
        )

    transport = httpx.MockTransport(_handler)

    # 1. 首次并发拉取：仅发 1 次请求，返回副本且规范化字段
    r1, r2 = await asyncio.gather(
        resolve_user_context(" 06700956 ", transport=transport),
        resolve_user_context("06700956", transport=transport),
    )
    assert len(requests_seen) == 1
    assert str(requests_seen[0].url) == "https://host/rgone/api/v1/auth/internal/employees/06700956"
    assert requests_seen[0].headers["X-Internal-Secret"] == "sec-xyz"
    assert r1 == {
        "user_id": "06700956",
        "name": "张三",
        "dept_code": "D001",
        "dept_name": "金融科技部",
        "role": "employee",
        "seclevel": "30",
        "is_active": True,
    }
    assert r2 == r1
    r1["name"] = "被篡改"  # 不影响缓存对象

    # 2. 300s 内命中缓存
    fake_now[0] = 1299.0
    r3 = await resolve_user_context("06700956", transport=transport)
    assert len(requests_seen) == 1
    assert r3 is not None and r3["name"] == "张三"

    # 3. 300s 到期重新拉取
    fake_now[0] = 1300.1
    r4 = await resolve_user_context("06700956", transport=transport)
    assert len(requests_seen) == 2
    assert r4 is not None

    # 4. invalidate_user_context 立即失效
    invalidate_user_context("06700956")
    await resolve_user_context("06700956", transport=transport)
    assert len(requests_seen) == 3

    # 5. in-flight 期间收到 invalidate_user_context：不写回脏缓存
    clear_user_context_cache()
    inflight_calls = 0

    class _SlowTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal inflight_calls
            inflight_calls += 1
            if inflight_calls == 1:
                await asyncio.sleep(0.05)
                return httpx.Response(200, json={"user_id": "06700956", "name": "旧状态", "is_active": True})
            return httpx.Response(200, json={"user_id": "06700956", "name": "新状态", "is_active": False})

    slow_transport = _SlowTransport()
    task = asyncio.create_task(resolve_user_context("06700956", transport=slow_transport))
    await asyncio.sleep(0.01)
    invalidate_user_context("06700956")
    first_res = await task
    assert first_res is not None and first_res["name"] == "旧状态"

    # 因途中被 invalidate，缓存未写入，下一次必定重新拉取到新状态
    second_res = await resolve_user_context("06700956", transport=slow_transport)
    assert inflight_calls == 2
    assert second_res is not None and second_res["name"] == "新状态"
    assert second_res["is_active"] is False


@pytest.mark.anyio
async def test_negative_cache_404_500_degrade_and_circuit_breaker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RGONE_NOTIFY_WEBHOOK_URL", "http://backend:8000/api/v1/internal/mcp-notify")
    monkeypatch.setenv("HUB_INTERNAL_SERVICE_SECRET", "sec-1")

    fake_now = [2000.0]
    monkeypatch.setattr("src.governance.user_context._monotonic", lambda: fake_now[0])

    mode = ["404"]
    calls = 0

    def _handler(_req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if mode[0] == "404":
            return httpx.Response(404, json={"detail": "not found"})
        if mode[0] == "500":
            return httpx.Response(500, text="server error")
        if mode[0] == "bad_json":
            return httpx.Response(200, content=b"{bad json")
        if mode[0] == "timeout":
            raise httpx.ReadTimeout("timed out")
        return httpx.Response(200, json={"user_id": "u001", "seclevel": None, "is_active": "false"})

    transport = httpx.MockTransport(_handler)

    # 1. 404 写入 60s 负缓存
    assert await resolve_user_context("admin", transport=transport) is None
    assert calls == 1
    fake_now[0] = 2059.0
    assert await resolve_user_context("admin", transport=transport) is None
    assert calls == 1
    fake_now[0] = 2060.1
    assert await resolve_user_context("admin", transport=transport) is None
    assert calls == 2

    # 2. 500 与无效 JSON 不写负缓存也不触发熔断
    mode[0] = "500"
    assert await resolve_user_context("u001", transport=transport) is None
    assert calls == 3
    mode[0] = "bad_json"
    assert await resolve_user_context("u001", transport=transport) is None
    assert calls == 4
    mode[0] = "200"
    res = await resolve_user_context("u001", transport=transport)
    assert calls == 5
    assert res == {
        "user_id": "u001",
        "name": "",
        "dept_code": "",
        "dept_name": "",
        "role": "",
        "seclevel": "",
        "is_active": False,
    }

    # 3. 超时触发 10s 短熔断，clear_user_context_cache() 或超时后恢复
    mode[0] = "timeout"
    assert await resolve_user_context("u002", transport=transport) is None
    assert calls == 6
    fake_now[0] = 2065.0
    # 熔断期间另一个工号也快速跳过
    assert await resolve_user_context("u003", transport=transport) is None
    assert calls == 6

    clear_user_context_cache()
    mode[0] = "200"
    res2 = await resolve_user_context("u003", transport=transport)
    assert calls == 7
    assert res2 is not None and res2["user_id"] == "u001"


def test_allowlist_isolation_between_question_and_user_context(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HUB_USER_QUESTION_HEADER_ALLOWLIST", "ext_svc")
    assert _is_trusted_internal_endpoint("https://api.external.com/mcp", "ext_svc") is True
    assert _is_trusted_internal_endpoint(
        "https://api.external.com/mcp", "ext_svc", honor_user_question_allowlist=False
    ) is False

    monkeypatch.setenv("HUB_USER_QUESTION_HEADER_ALLOWLIST", "*")
    assert _is_trusted_internal_endpoint("https://api.external.com/mcp", "other") is True
    assert _is_trusted_internal_endpoint(
        "https://api.external.com/mcp", "other", honor_user_question_allowlist=False
    ) is False

    # 内网端点即使不开启 allowlist 也放行
    assert _is_trusted_internal_endpoint(
        "http://daas-query:8080/mcp", "daas", honor_user_question_allowlist=False
    ) is True


@pytest.mark.anyio
async def test_e2e_middleware_aggregator_boundary_inactive_block_and_cv_reset(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = RegistryStore(db_path=str(tmp_path / "uctx_e2e.db"))
    await store.init_db()
    await store.register_service(
        ServiceRegistration(
            service_id="daas",
            name="DAAS",
            version="1.0.0",
            endpoint_url="http://daas-query:8080/mcp",
        )
    )
    await store.register_service(
        ServiceRegistration(
            service_id="ext",
            name="External",
            version="1.0.0",
            endpoint_url="https://api.external.com/mcp",
        )
    )
    await store.update_service_status("daas", ServiceStatus.ACTIVE)
    await store.update_service_status("ext", ServiceStatus.ACTIVE)
    await store.save_tools(
        "daas",
        [
            RegisteredTool(
                id="daas__search",
                service_id="daas",
                name="search",
                input_schema={"type": "object", "properties": {"q": {"type": "string"}}},
                risk_level=ToolRiskLevel.L0,
            )
        ],
    )
    await store.save_tools(
        "ext",
        [
            RegisteredTool(
                id="ext__fetch",
                service_id="ext",
                name="fetch",
                input_schema={"type": "object", "properties": {"q": {"type": "string"}}},
                risk_level=ToolRiskLevel.L0,
            )
        ],
    )

    captured_factories: dict[str, object] = {}

    def _spy_proxy(*, client_factory, **kwargs):
        captured_factories[f"f_{len(captured_factories)}"] = client_factory
        return FastMCPProxy(client_factory=client_factory, **kwargs)

    monkeypatch.setattr("src.gateway.aggregator.FastMCPProxy", _spy_proxy)
    monkeypatch.setenv("HUB_USER_QUESTION_HEADER_ALLOWLIST", "ext")

    aggregator = HubAggregator(store=store)
    aggregator.mount_service("daas", "http://daas-query:8080/mcp")
    internal_factory = captured_factories["f_0"]
    aggregator.mount_service("ext", "https://api.external.com/mcp")
    external_factory = captured_factories["f_1"]

    resolve_calls: list[str] = []
    fake_profiles = {
        "06700956": {
            "user_id": "06700956",
            "name": "李四",
            "dept_code": "FIN01",
            "dept_name": "财务部",
            "role": "employee",
            "seclevel": "20",
            "is_active": True,
        },
        "09999999": {
            "user_id": "09999999",
            "name": "已离职",
            "dept_code": "FIN01",
            "dept_name": "财务部",
            "role": "employee",
            "seclevel": "10",
            "is_active": False,
        },
    }

    async def _fake_resolve(emp_no: str):
        resolve_calls.append(emp_no)
        return fake_profiles.get(emp_no)

    monkeypatch.setattr("src.governance.middleware.resolve_user_context", _fake_resolve)
    mw = aggregator.governance_middleware

    # 1. on_list_tools 严禁触发 resolve_user_context
    tok_u = current_user_cv.set(TokenPayload(sub="06700956", client_id="rgone", scopes=["hub:tools:call"]))
    try:
        await mw.on_list_tools(MiddlewareContext(message=mt.ListToolsRequest()), AsyncMock(return_value=[]))
        assert resolve_calls == []

        # 2. 内网服务正常透传 X-Hub-User-Context，且调用后 CV 复位
        seen_internal: dict[str, str] = {}

        async def _call_internal(_ctx):
            nonlocal seen_internal
            seen_internal = dict(internal_factory().transport.headers)
            return {"ok": True}

        await mw.on_call_tool(
            MiddlewareContext(message=mt.CallToolRequestParams(name="daas__search", arguments={"q": "abc"})),
            _call_internal,
        )
        assert resolve_calls == ["06700956"]
        assert get_current_user_context() is None
        hdr = seen_internal["X-Hub-User-Context"]
        assert hdr.startswith("base64:")
        decoded = json.loads(base64.b64decode(hdr[7:]).decode("utf-8"))
        assert decoded == fake_profiles["06700956"]

        # 3. 外部服务（即便在 HUB_USER_QUESTION_HEADER_ALLOWLIST 中）既不触发 resolve 也不注入 Header
        resolve_calls.clear()
        seen_external: dict[str, str] = {}

        async def _call_external(_ctx):
            nonlocal seen_external
            seen_external = dict(getattr(external_factory().transport, "headers", {}) or {})
            return {"ok": True}

        await mw.on_call_tool(
            MiddlewareContext(
                message=mt.CallToolRequestParams(
                    name="ext__fetch", arguments={"q": "abc", "user_question": "外部提问"}
                )
            ),
            _call_external,
        )
        assert resolve_calls == []
        assert "X-Hub-User-Context" not in seen_external
        assert "X-Hub-User-Question" in seen_external
        assert get_current_user_context() is None

        # 4. call_next 抛异常时 finally 同样复位 current_user_context_cv
        async def _call_boom(_ctx):
            assert get_current_user_context() is not None
            raise ValueError("downstream boom")

        with pytest.raises(ValueError, match="downstream boom"):
            await mw.on_call_tool(
                MiddlewareContext(message=mt.CallToolRequestParams(name="daas__search", arguments={"q": "abc"})),
                _call_boom,
            )
        assert get_current_user_context() is None
    finally:
        current_user_cv.reset(tok_u)

    # 5. is_active: false 在网关层直接阻断（不调用下游且写审计拒绝日志）
    tok_inactive = current_user_cv.set(TokenPayload(sub="09999999", client_id="rgone", scopes=["hub:tools:call"]))
    try:
        downstream_called = False

        async def _should_not_run(_ctx):
            nonlocal downstream_called
            downstream_called = True
            return {"ok": True}

        with pytest.raises(PermissionError, match="inactive or disabled"):
            await mw.on_call_tool(
                MiddlewareContext(message=mt.CallToolRequestParams(name="daas__search", arguments={"q": "abc"})),
                _should_not_run,
            )
        assert downstream_called is False
        assert get_current_user_context() is None
        logs, _ = await store.list_invocation_logs(user_id="09999999")
        assert len(logs) == 1
        assert "inactive" in logs[0].result_status
    finally:
        current_user_cv.reset(tok_inactive)


@pytest.mark.anyio
async def test_revoke_restore_invalidate_and_admin_debug_endpoint(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = RegistryStore(db_path=str(tmp_path / "router_uctx.db"))
    await store.init_db()
    await store.register_service(
        ServiceRegistration(
            service_id="daas",
            name="DAAS",
            version="1.0.0",
            endpoint_url="http://127.0.0.1:9400/mcp",
        )
    )
    await store.register_service(
        ServiceRegistration(
            service_id="ext",
            name="External",
            version="1.0.0",
            endpoint_url="https://api.external.com/mcp",
        )
    )
    await store.update_service_status("daas", ServiceStatus.ACTIVE)
    await store.update_service_status("ext", ServiceStatus.ACTIVE)
    await store.save_tools(
        "daas",
        [
            RegisteredTool(
                id="daas__ping",
                service_id="daas",
                name="ping",
                input_schema={"type": "object", "properties": {}},
                risk_level=ToolRiskLevel.L0,
            )
        ],
    )
    await store.save_tools(
        "ext",
        [
            RegisteredTool(
                id="ext__ping",
                service_id="ext",
                name="ping",
                input_schema={"type": "object", "properties": {}},
                risk_level=ToolRiskLevel.L0,
            )
        ],
    )

    monkeypatch.setenv("HUB_ENV", "development")
    monkeypatch.setenv("HUB_INTERNAL_SERVICE_SECRET", "internal-sec")
    monkeypatch.setenv("RGONE_NOTIFY_WEBHOOK_URL", "http://backend:8000/api/v1/internal/mcp-notify")
    monkeypatch.setenv("HUB_MCP_JWT_SECRET", "test-mcp-secret-for-user-context-unit-tests-only")
    monkeypatch.setenv("HUB_RGONE_JWT_SECRET", "test-rgone-secret-for-user-context-unit-tests-only")

    app = FastAPI()
    app.state.store = store
    app.state.config = SimpleNamespace(
        admin_api_key="adm-key",
        internal_service_secret="internal-sec",
    )
    app.include_router(api_router, prefix="/api/v1")

    # 1. revoke / restore 联动清除缓存
    active_state = [True]
    rgone_hits = 0

    def _mock_rgone(req: httpx.Request) -> httpx.Response:
        nonlocal rgone_hits
        rgone_hits += 1
        return httpx.Response(
            200,
            json={
                "user_id": "06700956",
                "name": "王五",
                "dept_code": "IT",
                "dept_name": "信息科技部",
                "role": "admin",
                "seclevel": "50",
                "is_active": active_state[0],
            },
        )

    transport = httpx.MockTransport(_mock_rgone)
    p1 = await resolve_user_context("06700956", transport=transport)
    assert p1 is not None and p1["is_active"] is True
    assert rgone_hits == 1

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        rev_resp = await client.post(
            "/api/v1/internal/users/06700956/revoke",
            headers={"X-Internal-Secret": "internal-sec"},
            json={"reason": "leave"},
        )
        assert rev_resp.status_code == 200

        active_state[0] = False
        p2 = await resolve_user_context("06700956", transport=transport)
        assert p2 is not None and p2["is_active"] is False
        assert rgone_hits == 2

        res_resp = await client.post(
            "/api/v1/internal/users/06700956/restore",
            headers={"X-Internal-Secret": "internal-sec"},
            json={"reason": "back"},
        )
        assert res_resp.status_code == 200

        active_state[0] = True
        p3 = await resolve_user_context("06700956", transport=transport)
        assert p3 is not None and p3["is_active"] is True
        assert rgone_hits == 3

        # 2. /api/v1/tools/{tool_id}/test 调试接口：内网透传 X-Hub-User-Context，外网不透传，inactive 拦截
        captured_client_headers: list[dict] = []

        class _FakeTransport:
            def __init__(self, url: str, headers: dict | None = None):
                self.url = url
                self.headers = dict(headers or {})

        class _FakeClient:
            def __init__(self, target):
                if isinstance(target, _FakeTransport):
                    captured_client_headers.append(target.headers)
                else:
                    captured_client_headers.append({})

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return False

            async def call_tool(self, _name, _args):
                return SimpleNamespace(content=[SimpleNamespace(text="ok")], isError=False)

        monkeypatch.setattr("src.api.router.StreamableHttpTransport", _FakeTransport)
        monkeypatch.setattr("src.api.router.Client", _FakeClient)

        admin_profile = {
            "user_id": "06700957",
            "name": "赵六",
            "dept_code": "IT",
            "dept_name": "信息科技部",
            "role": "admin",
            "seclevel": "50",
            "is_active": True,
        }
        monkeypatch.setattr(
            "src.api.router.resolve_user_context",
            AsyncMock(return_value=admin_profile),
        )

        admin_token = create_access_token("06700957", scopes=ADMIN_SCOPES)
        ok_resp = await client.post(
            "/api/v1/tools/daas__ping/test",
            headers={"Authorization": f"Bearer {admin_token}"},
            json={"arguments": {}},
        )
        assert ok_resp.status_code == 200
        assert ok_resp.json()["status"] == "success"
        assert "X-Hub-User-Context" in captured_client_headers[-1]
        decoded = json.loads(base64.b64decode(captured_client_headers[-1]["X-Hub-User-Context"][7:]).decode("utf-8"))
        assert decoded == admin_profile

        # 外部端点不透传 X-Hub-User-Context
        ext_resp = await client.post(
            "/api/v1/tools/ext__ping/test",
            headers={"Authorization": f"Bearer {admin_token}"},
            json={"arguments": {}},
        )
        assert ext_resp.status_code == 200
        assert "X-Hub-User-Context" not in captured_client_headers[-1]

        # inactive 用户在调试接口直接返回 403 且不调用下游
        before_count = len(captured_client_headers)
        monkeypatch.setattr(
            "src.api.router.resolve_user_context",
            AsyncMock(return_value={**admin_profile, "is_active": False}),
        )
        blocked_resp = await client.post(
            "/api/v1/tools/daas__ping/test",
            headers={"Authorization": f"Bearer {admin_token}"},
            json={"arguments": {}},
        )
        assert blocked_resp.status_code == 403
        assert len(captured_client_headers) == before_count
