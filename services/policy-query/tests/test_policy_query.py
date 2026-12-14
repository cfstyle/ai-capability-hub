# -*- coding: utf-8 -*-
"""policy-query v2.0.0 极薄 HTTP 代理单元测试。"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

SERVICE_DIR = Path(__file__).resolve().parent.parent
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

import server  # noqa: E402


class _DummyContext:
    def __init__(self, headers: dict[str, str]) -> None:
        self.request_context = SimpleNamespace(request=SimpleNamespace(headers=headers))


def test_manifest_v2_schema_and_env_controls() -> None:
    manifest = json.loads((SERVICE_DIR / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["service_id"] == "policy-query"
    assert manifest["version"] == "2.0.4"
    assert server.SERVICE_VERSION == "2.0.4"
    assert manifest["credential_schema"] == {"enabled": False}

    tool_names = [t["name"] for t in manifest["tools"]]
    assert tool_names == [
        "search_policies",
        "get_policy_detail",
        "query_department_duties",
        "query_periodic_deliverables",
        "find_duty_owner",
        "query_external_regulations",
        "read_policy_fulltext",
    ]
    for tool in manifest["tools"]:
        assert tool["risk_level"] == "L1"
        assert tool["requires_confirmation"] is False

    env_map = {item["key"]: item for item in manifest["env_schema"]}
    assert set(env_map.keys()) == {
        "SMART_EXTRACTION_BASE_URL",
        "SMART_EXTRACTION_API_PREFIX",
        "SMART_EXTRACTION_API_KEY",
        "SMART_EXTRACTION_TIMEOUT_SECONDS",
        "MOCK_MODE",
    }
    assert env_map["SMART_EXTRACTION_API_KEY"]["type"] == "password"
    assert env_map["SMART_EXTRACTION_API_KEY"]["secret"] is True
    assert env_map["SMART_EXTRACTION_TIMEOUT_SECONDS"]["type"] == "number"
    assert env_map["MOCK_MODE"]["type"] == "boolean"
    assert env_map["MOCK_MODE"]["default"] == "false"


def test_mock_mode_all_seven_tools_and_healthz(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOCK_MODE", "true")
    monkeypatch.delenv("SMART_EXTRACTION_API_KEY", raising=False)

    results = [
        asyncio.run(server.search_policies(keyword="信息科技")),
        asyncio.run(server.get_policy_detail(policy_key="MOCK-POL-001")),
        asyncio.run(server.query_department_duties(department="科技部")),
        asyncio.run(server.query_periodic_deliverables(period="annual")),
        asyncio.run(server.find_duty_owner(topic="风险评估", use_semantic=True)),
        asyncio.run(server.query_external_regulations(regulation_keyword="指引")),
        asyncio.run(server.read_policy_fulltext(policy_key="MOCK-POL-001", keyword="第一条")),
    ]
    for res in results:
        assert res["ok"] is True
        assert res["success"] is True

    ov_text = asyncio.run(server.resource_catalog_overview())
    ov = json.loads(ov_text)
    assert ov["ok"] is True and ov["policy_count"] >= 1

    hz_resp = asyncio.run(server.healthz(None))  # type: ignore[arg-type]
    assert hz_resp.status_code == 200
    hz = json.loads(hz_resp.body.decode("utf-8"))
    assert hz["version"] == "2.0.4"
    assert hz["mode"] == "mock"
    assert hz["bridge_configured"] is False
    assert hz["overview"]["ok"] is True


def test_proxy_forwarding_all_tools_headers_and_healthz(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOCK_MODE", "false")
    monkeypatch.setenv("SMART_EXTRACTION_BASE_URL", "http://smart-ext.internal:8000")
    monkeypatch.setenv("SMART_EXTRACTION_API_PREFIX", "/api/mcp/policy")
    monkeypatch.setenv("SMART_EXTRACTION_API_KEY", "ext-secret-key")
    monkeypatch.setenv("SMART_EXTRACTION_TIMEOUT_SECONDS", "18")

    captured: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            {
                "path": request.url.path,
                "params": dict(request.url.params),
                "headers": dict(request.headers),
            }
        )
        return httpx.Response(200, json={"ok": True, "path": request.url.path, "policy_count": 307})

    monkeypatch.setattr(server, "_CUSTOM_HTTP_TRANSPORT", httpx.MockTransport(handler))
    ctx = _DummyContext({"X-Hub-User-Id": "u_067001"})

    r1 = asyncio.run(server.search_policies(keyword="外包", department="科技部", ctx=ctx))  # type: ignore[arg-type]
    r2 = asyncio.run(server.get_policy_detail(policy_key="POL-1", record_type="职责", ctx=ctx))  # type: ignore[arg-type]
    r3 = asyncio.run(server.query_department_duties(department="科技部", include_generic_subjects=True, ctx=ctx))  # type: ignore[arg-type]
    r4 = asyncio.run(server.query_periodic_deliverables(period="quarterly", ctx=ctx))  # type: ignore[arg-type]
    r5 = asyncio.run(server.find_duty_owner(topic="应急演练", use_semantic=False, ctx=ctx))  # type: ignore[arg-type]
    r6 = asyncio.run(server.query_external_regulations(regulation_keyword="指引", ctx=ctx))  # type: ignore[arg-type]
    r7 = asyncio.run(server.read_policy_fulltext(policy_key="POL-1", keyword="额度", max_chars=3000, ctx=ctx))  # type: ignore[arg-type]

    for res in (r1, r2, r3, r4, r5, r6, r7):
        assert res["ok"] is True and res["success"] is True

    expected_paths = [
        "/api/mcp/policy/search",
        "/api/mcp/policy/detail",
        "/api/mcp/policy/duties",
        "/api/mcp/policy/deliverables",
        "/api/mcp/policy/owner",
        "/api/mcp/policy/regulations",
        "/api/mcp/policy/fulltext",
    ]
    assert [c["path"] for c in captured] == expected_paths
    for c in captured:
        hdrs = c["headers"]  # type: ignore[assignment]
        assert hdrs["x-internal-api-key"] == "ext-secret-key"
        assert hdrs["x-hub-user-id"] == "u_067001"
    assert captured[4]["params"]["use_semantic"] == "false"  # type: ignore[index]
    assert captured[6]["params"]["max_chars"] == "3000"  # type: ignore[index]

    hz_resp = asyncio.run(server.healthz(None))  # type: ignore[arg-type]
    hz = json.loads(hz_resp.body.decode("utf-8"))
    assert hz["version"] == "2.0.4"
    assert hz["mode"] == "proxy"
    assert hz["bridge_configured"] is True
    assert hz["overview"]["policy_count"] == 307
    assert captured[-1]["path"] == "/api/mcp/policy/overview"


def test_missing_key_and_error_mappings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOCK_MODE", "false")
    monkeypatch.setenv("SMART_EXTRACTION_BASE_URL", "http://smart-ext.internal:8000")
    monkeypatch.delenv("SMART_EXTRACTION_API_KEY", raising=False)

    # 1. 未配密钥：fail-closed 返回 INVALID_CREDENTIALS
    res_no_key = asyncio.run(server.search_policies(keyword="科技"))
    assert res_no_key["ok"] is False
    assert res_no_key["success"] is False
    assert res_no_key["error_code"] == "INVALID_CREDENTIALS"

    # 2. HTTP 401 / 404 / 409 / 422 / 超时映射
    monkeypatch.setenv("SMART_EXTRACTION_API_KEY", "bad-key")

    for status_code, expected_code in (
        (401, "INVALID_CREDENTIALS"),
        (404, "NOT_FOUND"),
        (409, "AMBIGUOUS_POLICY"),
        (422, "INVALID_ARGUMENT"),
    ):
        def _status_handler(_req: httpx.Request, code=status_code) -> httpx.Response:
            return httpx.Response(code, json={"detail": f"err-{code}"})

        monkeypatch.setattr(server, "_CUSTOM_HTTP_TRANSPORT", httpx.MockTransport(_status_handler))
        err_res = asyncio.run(server.get_policy_detail(policy_key="P-1"))
        assert err_res["ok"] is False
        assert err_res["error_code"] == expected_code

    def _timeout_handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=req)

    monkeypatch.setattr(server, "_CUSTOM_HTTP_TRANSPORT", httpx.MockTransport(_timeout_handler))
    timeout_res = asyncio.run(server.read_policy_fulltext(policy_key="P-1"))
    assert timeout_res["ok"] is False
    assert timeout_res["error_code"] == "DOWNSTREAM_UNAVAILABLE"

    # 3. read_policy_fulltext max_chars 夹紧至 100~8000，防止传入过大值触发 422
    seen_max_chars: list[str] = []

    def _cap_handler(req: httpx.Request) -> httpx.Response:
        seen_max_chars.append(req.url.params["max_chars"])
        return httpx.Response(200, json={"ok": True, "content": "ok"})

    monkeypatch.setattr(server, "_CUSTOM_HTTP_TRANSPORT", httpx.MockTransport(_cap_handler))
    r_hi = asyncio.run(server.read_policy_fulltext(policy_key="P-1", max_chars=25000))
    r_lo = asyncio.run(server.read_policy_fulltext(policy_key="P-1", max_chars=10))
    assert r_hi["ok"] is True and r_lo["ok"] is True
    assert seen_max_chars == ["8000", "100"]


def test_fastmcp_import_priority() -> None:
    src = (SERVICE_DIR / "server.py").read_text(encoding="utf-8")
    assert "from fastmcp import Context, FastMCP" in src
    assert "mcp.server.fastmcp" not in src
    assert "mcp.server.mcpserver" not in src
