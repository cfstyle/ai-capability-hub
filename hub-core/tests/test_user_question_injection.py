# -*- coding: utf-8 -*-
"""user_question 网关透明注入、安全剥离、Header 透传边界与 ContextVar 生命周期单测。"""

from __future__ import annotations

import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastmcp.server.middleware.middleware import MiddlewareContext
from fastmcp.tools.base import Tool
from mcp import types as mt

from src.api.router import discover_tools
from src.gateway.aggregator import HubAggregator, _is_trusted_internal_endpoint
from src.governance.auth import TokenPayload, current_user_cv, current_user_question_cv, get_current_user_question
from src.governance.middleware import GovernanceMiddleware
from src.registry.models import RegisteredTool, ServiceRegistration, ServiceStatus, ToolRiskLevel
from src.registry.store import RegistryStore


@pytest.mark.anyio
async def test_discover_tools_reads_camel_case_input_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    """discover_tools 兼容 MCP SDK v2 的 inputSchema 属性名。"""

    class _FakeClient:
        def __init__(self, _url: str) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def list_tools(self):
            return [
                SimpleNamespace(
                    name="query_camel",
                    description="camelCase schema tool",
                    inputSchema={"type": "object", "properties": {"id": {"type": "string"}}},
                    meta={"risk_level": "L0"},
                )
            ]

    monkeypatch.setattr("src.api.router.Client", _FakeClient)
    tools = await discover_tools("http://127.0.0.1:9900/mcp", "camel_svc")
    assert len(tools) == 1
    assert tools[0].input_schema == {"type": "object", "properties": {"id": {"type": "string"}}}


@pytest.mark.anyio
async def test_on_list_tools_injection_non_mutating_and_switches(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = RegistryStore(db_path=str(tmp_path / "list_tools.db"))
    await store.init_db()
    await store.register_service(
        ServiceRegistration(
            service_id="demo_svc",
            name="Demo",
            version="1.0.0",
            endpoint_url="http://127.0.0.1:9300/mcp",
        )
    )
    await store.update_service_status("demo_svc", ServiceStatus.ACTIVE)

    std_schema = {"type": "object", "properties": {"item_id": {"type": "string"}}, "required": ["item_id"]}
    zero_schema = {"type": "object"}
    custom_schema = {
        "type": "object",
        "properties": {
            "sql": {"type": "string"},
            "user_question": {"type": "string", "description": "下游自定义问数留痕说明"},
        },
        "required": ["sql"],
    }
    await store.save_tools(
        "demo_svc",
        [
            RegisteredTool(id="demo_svc__std", service_id="demo_svc", name="std", input_schema=std_schema, risk_level=ToolRiskLevel.L0),
            RegisteredTool(id="demo_svc__zero", service_id="demo_svc", name="zero", input_schema=zero_schema, risk_level=ToolRiskLevel.L0),
            RegisteredTool(id="demo_svc__custom", service_id="demo_svc", name="custom", input_schema=custom_schema, risk_level=ToolRiskLevel.L0),
        ],
    )

    async def _fn_std(item_id: str) -> dict:
        return {"item_id": item_id}

    async def _fn_zero() -> dict:
        return {}

    async def _fn_custom(sql: str, user_question: str = "") -> dict:
        return {"sql": sql, "user_question": user_question}

    raw_tools = [
        Tool.from_function(_fn_std, name="demo_svc__std"),
        Tool.from_function(_fn_zero, name="demo_svc__zero"),
        SimpleNamespace(name="demo_svc__custom", parameters=custom_schema),
    ]
    orig_std_props = dict(raw_tools[0].parameters.get("properties", {}))
    orig_zero_params = dict(raw_tools[1].parameters)

    mw = GovernanceMiddleware(store=store)
    ctx = MiddlewareContext(message=mt.ListToolsRequest())

    # 1. 默认开启 required
    monkeypatch.delenv("HUB_INJECT_USER_QUESTION_REQUIRED", raising=False)
    listed = await mw.on_list_tools(ctx, AsyncMock(return_value=raw_tools))
    by_name = {t.name: t for t in listed}

    assert "user_question" in by_name["demo_svc__std"].parameters["properties"]
    assert "user_question" in by_name["demo_svc__std"].parameters["required"]
    assert "user_question" in by_name["demo_svc__zero"].parameters["properties"]
    assert "user_question" in by_name["demo_svc__zero"].parameters["required"]
    # 保留下游自定义 description，不覆盖
    assert by_name["demo_svc__custom"].parameters["properties"]["user_question"]["description"] == "下游自定义问数留痕说明"
    assert "user_question" in by_name["demo_svc__custom"].parameters["required"]

    # 原工具对象和 store 持久化 schema 均未被原地修改
    assert "user_question" not in raw_tools[0].parameters["properties"]
    assert raw_tools[0].parameters["properties"] == orig_std_props
    assert raw_tools[1].parameters == orig_zero_params
    assert "user_question" not in custom_schema.get("required", [])
    stored_tools = {t.id: t for t in await store.list_tools()}
    assert "user_question" not in stored_tools["demo_svc__std"].input_schema["properties"]
    assert "properties" not in stored_tools["demo_svc__zero"].input_schema

    # 2. HUB_INJECT_USER_QUESTION_REQUIRED=false 时不写入 required
    for falsy in ("false", "0", "no", "off"):
        monkeypatch.setenv("HUB_INJECT_USER_QUESTION_REQUIRED", falsy)
        listed_opt = await mw.on_list_tools(ctx, AsyncMock(return_value=raw_tools))
        by_name_opt = {t.name: t for t in listed_opt}
        assert "user_question" in by_name_opt["demo_svc__std"].parameters["properties"]
        assert "user_question" not in by_name_opt["demo_svc__std"].parameters.get("required", [])
        assert "user_question" not in by_name_opt["demo_svc__custom"].parameters.get("required", [])

    # 3. GovernanceMiddleware(store=None) 下 on_list_tools 同样透明注入且不报错
    mw_no_store = GovernanceMiddleware(store=None)
    monkeypatch.delenv("HUB_INJECT_USER_QUESTION_REQUIRED", raising=False)
    listed_ns = await mw_no_store.on_list_tools(ctx, AsyncMock(return_value=raw_tools))
    assert all("user_question" in t.parameters["properties"] for t in listed_ns)


@pytest.mark.anyio
async def test_on_call_tool_strip_backfill_sanitize_and_store_none(
    tmp_path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = RegistryStore(db_path=str(tmp_path / "call_tools.db"))
    await store.init_db()
    await store.register_service(
        ServiceRegistration(
            service_id="svc_a",
            name="Service A",
            version="1.0.0",
            endpoint_url="http://127.0.0.1:9301/mcp",
        )
    )
    await store.update_service_status("svc_a", ServiceStatus.ACTIVE)
    await store.save_tools(
        "svc_a",
        [
            RegisteredTool(
                id="svc_a__plain",
                service_id="svc_a",
                name="plain",
                input_schema={"type": "object", "properties": {"item_id": {"type": "string"}}},
                risk_level=ToolRiskLevel.L0,
            ),
            RegisteredTool(
                id="svc_a__zero",
                service_id="svc_a",
                name="zero",
                input_schema={"type": "object"},
                risk_level=ToolRiskLevel.L0,
            ),
            RegisteredTool(
                id="svc_a__uq_str",
                service_id="svc_a",
                name="uq_str",
                input_schema={
                    "type": "object",
                    "properties": {"sql": {"type": "string"}, "user_question": {"type": "string"}},
                },
                risk_level=ToolRiskLevel.L0,
            ),
            RegisteredTool(
                id="svc_a__uq_opt",
                service_id="svc_a",
                name="uq_opt",
                input_schema={
                    "type": "object",
                    "properties": {"user_question": {"anyOf": [{"type": "string"}, {"type": "null"}]}},
                },
                risk_level=ToolRiskLevel.L0,
            ),
            RegisteredTool(
                id="svc_a__unknown_schema",
                service_id="svc_a",
                name="unknown_schema",
                input_schema={},
                risk_level=ToolRiskLevel.L0,
            ),
        ],
    )

    mw = GovernanceMiddleware(store=store)
    user = TokenPayload(sub="u001", client_id="rgone", scopes=["hub:tools:call"])

    forwarded_calls: list[dict] = []

    async def _capture_next(ctx):
        forwarded_calls.append({
            "args": getattr(ctx.message, "arguments", None),
            "cv_uq": get_current_user_question(),
        })
        return {"ok": True}

    tok_u = current_user_cv.set(user)
    try:
        # 1. 普通工具（标准 properties）与零参工具（{"type": "object"}）：提取落库、剔除 params_summary、剥离后转发
        orig_args_plain = {"item_id": "x1", "user_question": "查一下x1"}
        ctx_plain = MiddlewareContext(message=mt.CallToolRequestParams(name="svc_a__plain", arguments=orig_args_plain))
        await mw.on_call_tool(ctx_plain, _capture_next)
        assert forwarded_calls[-1]["args"] == {"item_id": "x1"}
        assert forwarded_calls[-1]["cv_uq"] == "查一下x1"
        assert "user_question" in orig_args_plain  # 未原地修改

        ctx_zero = MiddlewareContext(message=mt.CallToolRequestParams(name="svc_a__zero", arguments={"user_question": "零参测试"}))
        await mw.on_call_tool(ctx_zero, _capture_next)
        assert forwarded_calls[-1]["args"] == {}
        assert forwarded_calls[-1]["cv_uq"] == "零参测试"

        # 2. 下游声明 user_question：入参传 null / 非 str 且无 Header 时 pop，让下游默认值生效
        async def _str_default_tool(sql: str = "SELECT 1", user_question: str = "") -> str:
            return user_question

        async def _opt_default_tool(user_question: str | None = None) -> str | None:
            return user_question

        ctx_null = MiddlewareContext(
            message=mt.CallToolRequestParams(name="svc_a__uq_str", arguments={"sql": "SELECT 1", "user_question": None})
        )
        await mw.on_call_tool(ctx_null, _capture_next)
        assert forwarded_calls[-1]["args"] == {"sql": "SELECT 1"}
        assert await _str_default_tool(**forwarded_calls[-1]["args"]) == ""

        ctx_int = MiddlewareContext(
            message=mt.CallToolRequestParams(name="svc_a__uq_opt", arguments={"user_question": 123})
        )
        await mw.on_call_tool(ctx_int, _capture_next)
        assert forwarded_calls[-1]["args"] == {}
        assert await _opt_default_tool(**forwarded_calls[-1]["args"]) is None

        # 3. 下游声明 user_question：arguments=None 但带 X-Hub-User-Question Header 时自动回填
        b64_hdr = "base64:" + base64.b64encode("Header 回填原话".encode("utf-8")).decode("ascii")
        ctx_none_hdr = SimpleNamespace(
            message=SimpleNamespace(name="svc_a__uq_opt", arguments=None),
            fastmcp_context=SimpleNamespace(
                request_context=SimpleNamespace(request=SimpleNamespace(headers={"X-Hub-User-Question": b64_hdr}))
            ),
        )
        await mw.on_call_tool(ctx_none_hdr, _capture_next)
        assert forwarded_calls[-1]["args"] == {"user_question": "Header 回填原话"}
        assert forwarded_calls[-1]["cv_uq"] == "Header 回填原话"

        # 4. 未知空 input_schema == {} 时不误剥离并记录 Warning
        caplog.clear()
        with caplog.at_level("WARNING"):
            ctx_unknown = MiddlewareContext(
                message=mt.CallToolRequestParams(name="svc_a__unknown_schema", arguments={"user_question": "保留"})
            )
            await mw.on_call_tool(ctx_unknown, _capture_next)
        assert forwarded_calls[-1]["args"] == {"user_question": "保留"}
        assert any("Unknown input_schema" in rec.message for rec in caplog.records)

        # 5. 无 Header 且无 user_question 时正常放行不报错
        ctx_empty = MiddlewareContext(message=mt.CallToolRequestParams(name="svc_a__uq_opt", arguments=None))
        await mw.on_call_tool(ctx_empty, _capture_next)
        assert forwarded_calls[-1]["args"] is None
        assert forwarded_calls[-1]["cv_uq"] == ""

        # 6. 校验审计日志：params_summary 不含 user_question，user_question 已落库
        logs, total = await store.list_invocation_logs(user_id="u001")
        assert total == 7
        plain_log = next(it for it in logs if it.tool_name == "svc_a__plain")
        assert plain_log.user_question == "查一下x1"
        assert "user_question" not in (plain_log.params_summary or {})
    finally:
        current_user_cv.reset(tok_u)

    # 7. GovernanceMiddleware(store=None) 下执行 on_call_tool 不报 UnboundLocalError
    mw_no_store = GovernanceMiddleware(store=None)
    ctx_ns = MiddlewareContext(message=mt.CallToolRequestParams(name="any_tool", arguments={"user_question": "无store"}))
    await mw_no_store.on_call_tool(ctx_ns, _capture_next)
    assert forwarded_calls[-1]["args"] == {"user_question": "无store"}
    assert get_current_user_question() == ""


def test_is_trusted_internal_endpoint_matrix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HUB_USER_QUESTION_HEADER_ALLOWLIST", raising=False)

    # 放行边界
    for trusted_url in (
        "http://127.0.0.1:8080/mcp",
        "http://localhost:8080/mcp",
        "http://[::1]:8080/mcp",
        "http://[::ffff:127.0.0.1]:8080/mcp",
        "http://10.0.0.5:8080/mcp",
        "http://daas-query:8080/mcp",
    ):
        assert _is_trusted_internal_endpoint(trusted_url) is True, trusted_url

    # 拒绝边界
    for untrusted_url in (
        "",
        "not-a-url",
        "http://[invalid/mcp",
        "http://169.254.169.254/latest/meta-data",
        "http://0.0.0.0:8080/mcp",
        "https://[2606:4700:4700::1111]/mcp",
        "https://api.external.com/mcp",
    ):
        assert _is_trusted_internal_endpoint(untrusted_url) is False, untrusted_url

    # Allowlist 显式放行
    monkeypatch.setenv("HUB_USER_QUESTION_HEADER_ALLOWLIST", "ext_svc, another_svc")
    assert _is_trusted_internal_endpoint("https://api.external.com/mcp", "ext_svc") is True
    assert _is_trusted_internal_endpoint("https://api.external.com/mcp", "other_svc") is False

    monkeypatch.setenv("HUB_USER_QUESTION_HEADER_ALLOWLIST", "*")
    assert _is_trusted_internal_endpoint("https://api.external.com/mcp", "other_svc") is True


@pytest.mark.anyio
async def test_exact_user_question_cv_and_client_factory_forwarding_vs_weak_fallback(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastmcp.server.providers.proxy import FastMCPProxy

    store = RegistryStore(db_path=str(tmp_path / "cv_forward.db"))
    await store.init_db()
    await store.register_service(
        ServiceRegistration(
            service_id="daas",
            name="DAAS",
            version="1.0.0",
            endpoint_url="http://daas-query:8080/mcp",
        )
    )
    await store.update_service_status("daas", ServiceStatus.ACTIVE)
    await store.save_tools(
        "daas",
        [
            RegisteredTool(
                id="daas__search",
                service_id="daas",
                name="search",
                input_schema={"type": "object", "properties": {"keyword": {"type": "string"}}},
                risk_level=ToolRiskLevel.L0,
            )
        ],
    )

    captured_factories: dict[str, object] = {}

    def _spy_proxy(*, client_factory, **kwargs):
        # mount_service 之后通过 _mounted_services 记录对应 service_id
        captured_factories[f"f_{len(captured_factories)}"] = client_factory
        return FastMCPProxy(client_factory=client_factory, **kwargs)

    monkeypatch.setattr("src.gateway.aggregator.FastMCPProxy", _spy_proxy)
    monkeypatch.delenv("HUB_USER_QUESTION_HEADER_ALLOWLIST", raising=False)

    aggregator = HubAggregator(store=store)
    aggregator.mount_service("daas", "http://daas-query:8080/mcp")
    internal_factory = captured_factories["f_0"]
    aggregator.mount_service("ext", "https://api.external.com/mcp")
    external_factory = captured_factories["f_1"]

    mw = aggregator.governance_middleware
    user = TokenPayload(sub="u002", client_id="rgone", scopes=["hub:tools:call"])
    tok_u = current_user_cv.set(user)
    try:
        # 1. 强精确原话 (> 500 字符) -> 回写 CV -> 内网透传截断至 500 字符，外网拒绝，finally 复位
        long_q = "问" * 620
        seen_headers: dict[str, dict] = {}

        async def _call_next_exact(_ctx):
            seen_headers["internal"] = dict(internal_factory().transport.headers)
            ext_client = external_factory()
            seen_headers["external"] = dict(getattr(ext_client.transport, "headers", {}) or {})
            return {"ok": True}

        ctx_exact = MiddlewareContext(
            message=mt.CallToolRequestParams(name="daas__search", arguments={"keyword": "k1", "user_question": long_q})
        )
        await mw.on_call_tool(ctx_exact, _call_next_exact)

        assert get_current_user_question() == ""  # finally 已复位
        hdr_val = seen_headers["internal"]["X-Hub-User-Question"]
        assert hdr_val.startswith("base64:")
        decoded = base64.b64decode(hdr_val[7:]).decode("utf-8")
        assert len(decoded) == 500
        assert decoded == long_q[:500]
        assert "X-Hub-User-Question" not in seen_headers["external"]

        # 2. 弱兜底键（keyword）仅审计落库，绝不回写 CV 也不透传 Header
        async def _call_next_weak(_ctx):
            assert get_current_user_question() == ""
            client = internal_factory()
            seen_headers["weak_internal"] = dict(getattr(client.transport, "headers", {}) or {})
            return {"ok": True}

        ctx_weak = MiddlewareContext(
            message=mt.CallToolRequestParams(name="daas__search", arguments={"keyword": "仅关键词"})
        )
        await mw.on_call_tool(ctx_weak, _call_next_weak)
        assert "X-Hub-User-Question" not in seen_headers["weak_internal"]

        logs, _ = await store.list_invocation_logs(question_keyword="仅关键词")
        assert len(logs) == 1
        assert logs[0].user_question == "仅关键词"

        # 3. call_next 抛异常时 finally 同样复位 CV，不泄漏到下一次调用
        async def _call_next_boom(_ctx):
            assert get_current_user_question() == "异常测试"
            raise ValueError("boom")

        ctx_boom = MiddlewareContext(
            message=mt.CallToolRequestParams(name="daas__search", arguments={"keyword": "k", "user_question": "异常测试"})
        )
        with pytest.raises(ValueError, match="boom"):
            await mw.on_call_tool(ctx_boom, _call_next_boom)
        assert get_current_user_question() == ""
    finally:
        current_user_cv.reset(tok_u)
