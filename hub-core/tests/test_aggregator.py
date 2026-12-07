"""HubAggregator 单元与集成测试"""

import json
import pytest
from fastapi.testclient import TestClient
from fastmcp import FastMCP

from src.gateway.aggregator import HubAggregator, create_aggregator
from src.governance.middleware import current_invocation_credential_cv
from src.main import app


def test_aggregator_creation():
    """验证 HubAggregator 初始化参数与属性"""
    aggregator = create_aggregator("Test Hub", "1.0.0")
    assert isinstance(aggregator, HubAggregator)
    assert aggregator.mcp.name == "Test Hub"
    assert aggregator._mounted_services == {}


def test_aggregator_mount_subservice():
    """验证 HubAggregator 记录挂载服务"""
    aggregator = create_aggregator("Test Hub")
    aggregator.mount_service("ticm", "http://localhost:8081/mcp")
    assert "ticm" in aggregator._mounted_services
    assert aggregator._mounted_services["ticm"] == "http://localhost:8081/mcp"


def test_mcp_endpoint_mounted():
    """验证 FastAPI 实例正确挂载了 /mcp 端点并响应"""
    with TestClient(app) as client:
        # initialize 请求
        response = client.post(
            "/mcp/",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "test-suite", "version": "1.0"},
                },
            },
        )
        assert response.status_code == 200
        assert "AI Capability Hub" in response.text


def test_production_loopback_credential_forwarding(monkeypatch, caplog):
    """生产模式下默认放行内网 HTTP 并记录 warning；开启严格开关时仅允许托管回环 HTTP，阻断外接明文 HTTP"""
    from fastmcp.server.providers.proxy import FastMCPProxy

    captured_factories = []

    def _spy_proxy(*, client_factory, **kwargs):
        captured_factories.append(client_factory)
        return FastMCPProxy(client_factory=client_factory, **kwargs)

    monkeypatch.setattr("src.gateway.aggregator.FastMCPProxy", _spy_proxy)
    monkeypatch.setenv("HUB_ENV", "production")
    aggregator = create_aggregator("Test Hub")
    token = current_invocation_credential_cv.set(
        {
            "service_id": "ticm",
            "user_id": "06700956",
            "credential_version": 2,
            "credentials": {"username": "u1", "password": "p1"},
            "runtime_mode": "managed_process",
        }
    )
    try:
        # 1. 默认 HUB_REQUIRE_HTTPS_FOR_CREDENTIALS 未设置：托管回环与外接 HTTP 均放行（外接 HTTP 触发 warning）
        monkeypatch.delenv("HUB_REQUIRE_HTTPS_FOR_CREDENTIALS", raising=False)
        for loopback_url in (
            "http://127.0.0.1:8081/mcp",
            "http://localhost:8081/mcp",
            "http://[::1]:8081/mcp",
        ):
            aggregator.mount_service("ticm", loopback_url)
            client = captured_factories[-1]()
            assert client.transport.headers["X-Hub-User-Id"] == "06700956"
            assert client.transport.headers["X-Hub-Credential-Version"] == "2"
            assert json.loads(client.transport.headers["X-Hub-User-Credentials"]) == {
                "username": "u1",
                "password": "p1",
            }

        caplog.clear()
        with caplog.at_level("WARNING"):
            aggregator.mount_service("ticm", "http://10.0.0.5/mcp")
            ext_client = captured_factories[-1]()
            assert ext_client.transport.headers["X-Hub-User-Id"] == "06700956"
        assert any("non-HTTPS" in r.message for r in caplog.records)

        # 2. 显式开启 HUB_REQUIRE_HTTPS_FOR_CREDENTIALS=true：托管回环放行，外接 HTTP 拒绝
        monkeypatch.setenv("HUB_REQUIRE_HTTPS_FOR_CREDENTIALS", "true")
        aggregator.mount_service("ticm", "http://127.0.0.1:8081/mcp")
        assert captured_factories[-1]().transport.headers["X-Hub-User-Id"] == "06700956"

        aggregator.mount_service("ticm", "http://10.0.0.5/mcp")
        with pytest.raises(PermissionError, match="unprotected transport"):
            captured_factories[-1]()
    finally:
        current_invocation_credential_cv.reset(token)
