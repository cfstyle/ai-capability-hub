"""Exercise identity headers across the real Streamable HTTP boundary."""

import asyncio
from contextlib import contextmanager
import io
import json
from pathlib import Path
from secrets import token_urlsafe
import socket
from threading import Thread
import time
from zipfile import ZIP_DEFLATED, ZipFile

from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.server.dependencies import get_http_request
import httpx
import pytest
import uvicorn

from src.config import load_config
from src.gateway.plugin_manager import plugin_manager
from src.governance.auth import ADMIN_SCOPES, create_access_token
from src.main import build_app


@contextmanager
def serve_on_loopback(app):
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="on"))
    thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 30
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started, "The local MCP test server did not start"
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        listener.close()


@pytest.fixture
def isolated_hub(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_DATABASE_URL", f"sqlite:///{(tmp_path / 'hub.db').as_posix()}")
    monkeypatch.setenv("HUB_UPSTREAM_SERVICES", "[]")
    monkeypatch.setenv("HUB_ENV", "development")
    monkeypatch.setenv("HUB_MCP_JWT_SECRET", token_urlsafe(48))
    monkeypatch.setenv("HUB_RGONE_JWT_SECRET", token_urlsafe(48))
    monkeypatch.setenv("FASTMCP_CHECK_FOR_UPDATES", "off")
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    monkeypatch.setattr(plugin_manager, "services_dir", plugins)
    load_config.cache_clear()
    yield
    load_config.cache_clear()


def bearer_for(subject, scopes=None):
    return {"Authorization": f"Bearer {create_access_token(subject, scopes=scopes)}"}


def call_gateway(base_url, tool_name, arguments, headers=None):
    async def invoke():
        async with Client(StreamableHttpTransport(f"{base_url}/mcp", headers=headers)) as client:
            result = await client.call_tool(tool_name, arguments)
            return json.loads(result.content[0].text)

    return asyncio.run(invoke())


def header_summary(headers):
    return {
        "user_id": headers.get("x-hub-user-id"),
        "authorization": "authorization" in headers,
        "personal_credentials": "x-hub-user-credentials" in headers,
        "credential_version": "x-hub-credential-version" in headers,
    }


def expected_headers(user_id):
    return {
        "user_id": user_id,
        "authorization": False,
        "personal_credentials": False,
        "credential_version": False,
    }


@pytest.mark.parametrize("hub_env", ["development", "production"])
def test_gateway_and_admin_debug_identity_headers(isolated_hub, monkeypatch, hub_env):
    monkeypatch.setenv("HUB_ENV", hub_env)
    downstream = FastMCP("identity-probe")
    observed = []

    @downstream.tool()
    def read_headers() -> dict:
        return header_summary(get_http_request().headers)

    async def observe_initialization(scope, receive, send):
        if scope["type"] == "http":
            observed.append(header_summary(httpx.Headers(scope["headers"])))
        await downstream_app(scope, receive, send)

    downstream_app = downstream.http_app(stateless_http=True)
    with serve_on_loopback(observe_initialization) as downstream_url:
        monkeypatch.setenv("HUB_UPSTREAM_SERVICES", json.dumps([
            {"service_id": "identity", "endpoint_url": f"{downstream_url}/mcp"},
        ]))
        with serve_on_loopback(build_app()) as hub_url:
            assert observed, "Startup discovery must reach the downstream MCP server"
            assert all(result == expected_headers(None) for result in observed)

            assert call_gateway(hub_url, "identity_read_headers", {}, {
                **bearer_for("008001"),
                "X-Hub-User-Id": "spoofed",
            }) == expected_headers("008001")
            assert call_gateway(hub_url, "identity_read_headers", {}, {
                "X-Hub-User-Id": "spoofed",
            }) == expected_headers(None)

            with httpx.Client(base_url=hub_url, timeout=15, trust_env=False) as client:
                debug = client.post(
                    "/api/v1/tools/identity__read_headers/test",
                    json={"arguments": {}},
                    headers=bearer_for("008009", ADMIN_SCOPES),
                )
                assert debug.status_code == 200
                assert debug.json()["status"] == "success"
                assert json.loads(debug.json()["result"][0]) == expected_headers("008009")


def test_xiaomishu_publish_and_self_message_in_mock_mode(isolated_hub):
    plugin_directory = Path(__file__).resolve().parents[2] / "services" / "xiaomishu"
    files = ("manifest.json", "server.py", ".env.example", "requirements.txt", "README.md", "tests/test_server.py")
    buffer = io.BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        for name in files:
            archive.write(plugin_directory / name, f"xiaomishu/{name}")
    package = buffer.getvalue()
    inspected = plugin_manager.inspect_plugin_zip(package)
    assert inspected["valid"] and inspected["service_id"] == "xiaomishu"
    expected_version = json.loads((plugin_directory / "manifest.json").read_text(encoding="utf-8"))["version"]
    assert inspected["version"] == expected_version
    assert inspected["env_schema"]
    assert inspected["tools"][0]["requires_credentials"] is False

    app = build_app()
    admin = bearer_for("008009", ADMIN_SCOPES)
    with serve_on_loopback(app) as hub_url, httpx.Client(base_url=hub_url, timeout=60, trust_env=False) as client:
        published = client.post(
            "/api/v1/plugins/publish",
            headers=admin,
            files={"file": ("xiaomishu-v1.0.2.zip", package, "application/zip")},
            data={"env_config": json.dumps({"items": [
                {"key": "MOCK_MODE", "value": "true"},
                {"key": "XIAOMISHU_PUSH_URL", "value": "http://127.0.0.1:1/mock-unused"},
            ]})},
        )
        assert published.status_code == 200, published.text
        assert published.json()["runtime_mode"] == "managed_process"
        response = client.get("/api/v1/tools?service_id=xiaomishu", headers=admin)
        assert response.status_code == 200
        tool = next(item for item in response.json() if item["name"] == "send_wecom_to_self")
        assert tool["requires_credentials"] is False
        asyncio.run(app.state.store.grant_tools("008001", [tool["id"]]))

        sent = call_gateway(hub_url, "xiaomishu_send_wecom_to_self", {"content": "模拟消息"}, {
            **bearer_for("008001"),
            "X-Hub-User-Id": "@all",
        })
        assert sent["success"] and sent["mock"]
        assert sent["data"]["touser"] == "008001"

        debug = client.post(
            "/api/v1/tools/xiaomishu__send_wecom_to_self/test",
            headers=admin,
            json={"arguments": {"content": "模拟调试"}},
        )
        assert debug.status_code == 200
        sent_in_debug = json.loads(debug.json()["result"][0])
        assert sent_in_debug["success"] and sent_in_debug["mock"]
        assert sent_in_debug["data"]["touser"] == "008009"
