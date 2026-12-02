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


def test_production_loopback_credential_forwarding(monkeypatch):
    """生产模式下允许向同机环回 http 子进程透传凭据，阻断非环回明文 http"""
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
        }
    )
    try:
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

        aggregator.mount_service("ticm", "http://10.0.0.5/mcp")
        with pytest.raises(PermissionError, match="unprotected transport"):
            captured_factories[-1]()
    finally:
        current_invocation_credential_cv.reset(token)
