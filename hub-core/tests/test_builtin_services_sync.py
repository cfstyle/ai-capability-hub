import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from src.gateway.plugin_manager import plugin_manager
from src.main import build_app


SERVER = """
import os

from fastmcp import FastMCP
from starlette.responses import JSONResponse

mcp = FastMCP("builtin-fixture")

@mcp.custom_route("/healthz", methods=["GET"])
async def health(request):
    return JSONResponse({"value": os.environ.get("BUILTIN_VALUE"), "pid": os.getpid()})

@mcp.tool()
def ping():
    return "pong"

if __name__ == "__main__":
    mcp.run(transport="streamable-http", host=os.environ["MCP_HOST"], port=int(os.environ["MCP_PORT"]))
"""
ADMIN = {"X-Admin-Key": "builtin-fixture-admin"}
SYNC = "/api/v1/services/sync-builtin"


@pytest.fixture
def builtin_app(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_DATABASE_URL", f"sqlite:///{(tmp_path / 'hub.db').as_posix()}")
    monkeypatch.setenv("HUB_ENV", "development")
    monkeypatch.setenv("HUB_ADMIN_API_KEY", ADMIN["X-Admin-Key"])
    monkeypatch.setenv("HUB_UPSTREAM_SERVICES", "[]")
    monkeypatch.setenv("HUB_AUTO_SYNC_BUILTIN_SERVICES", "true")
    monkeypatch.setenv("HUB_BUILTIN_SERVICES", "good-service,bad-service")
    monkeypatch.setenv("FASTMCP_CHECK_FOR_UPDATES", "off")
    directory = tmp_path / "services"
    directory.mkdir()
    monkeypatch.setattr(plugin_manager, "services_dir", directory)
    for service_id in ("good-service", "bad-service", "disabled-service", "filtered-service", "python-mcp-demo"):
        service = directory / service_id
        service.mkdir()
        (service / "manifest.json").write_text(json.dumps({
            "service_id": service_id,
            "name": service_id,
            "version": "1.1.0",
            "env_schema": [{"key": "BUILTIN_VALUE", "label": "Value", "default": "default-value"}],
            "tools": [{"name": "ping", "risk_level": "L0"}],
        }), encoding="utf-8")
        (service / "server.py").write_text("def invalid(" if service_id == "bad-service" else SERVER, encoding="utf-8")
    (directory / "builtin-services.json").write_text(json.dumps({"services": [
        {"service_id": "bad-service", "enabled": True},
        {"service_id": "good-service", "enabled": True, "category": "analytics", "owner": "ops"},
        {"service_id": "disabled-service", "enabled": False},
        {"service_id": "filtered-service", "enabled": True},
    ]}), encoding="utf-8")
    return lambda: TestClient(build_app(), headers=ADMIN)


def get_service(client, service_id="good-service"):
    response = client.get(f"/api/v1/services/{service_id}")
    assert response.status_code == 200, response.text
    return response.json()


def health(service):
    return httpx.get(service["endpoint_url"].replace("/mcp", "/healthz"), trust_env=False, timeout=5).json()


def test_builtin_startup_whitelist_failure_isolation_and_idempotence(builtin_app):
    with builtin_app() as client:
        assert client.get("/healthz").status_code == 200
        services = {service["id"]: service for service in client.get("/api/v1/services").json()}
        assert set(services) == {"bad-service", "good-service"}
        assert services["bad-service"]["status"] == "degraded"
        good = services["good-service"]
        assert good["status"] == "active" and good["runtime_mode"] == "managed_process"
        assert (good["category"], good["owner"]) == ("analytics", "ops")
        assert client.app.state.aggregator._mounted_services["good-service"] == good["endpoint_url"]
        assert client.get("/api/v1/tools/good-service__ping").json()["name"] == "ping"
        initial = health(good)
        assert initial["value"] == "default-value"
        summary = client.post(SYNC).json()
        assert not summary["synced"] and summary["failed"][0]["service_id"] == "bad-service"
        assert health(good)["pid"] == initial["pid"]

        response = client.put("/api/v1/services/good-service/env-config", json={
            "items": [{"key": "BUILTIN_VALUE", "value": "preserved"}],
        })
        assert response.status_code == 200, response.text
        tool = client.get("/api/v1/tools/good-service__ping").json()
        response = client.patch(f"/api/v1/tools/{tool['id']}/policy", json={"risk_level": "L1"})
        assert response.status_code == 200, response.text
        saved_version = get_service(client)["env_config_version"]
        endpoint = good["endpoint_url"]

    with builtin_app() as client:
        good = get_service(client)
        assert good["endpoint_url"] == endpoint
        assert good["env_config_version"] == good["applied_env_config_version"] == saved_version
        assert health(good)["value"] == "preserved"
        assert client.get("/api/v1/tools/good-service__ping").json()["risk_level"] == "L1"


def test_builtin_does_not_restart_inactive_service(builtin_app):
    with builtin_app() as client:
        response = client.put("/api/v1/services/good-service/status", json={"status": "inactive"})
        assert response.status_code == 200, response.text
        assert not plugin_manager.is_service_running("good-service")
        summary = client.post(SYNC).json()
        assert any(item["service_id"] == "good-service" for item in summary["skipped"])

    with builtin_app() as client:
        assert get_service(client)["status"] == "inactive"
        assert not plugin_manager.is_service_running("good-service")
        assert "good-service" not in client.app.state.aggregator._mounted_services
        assert client.post(SYNC, headers={"X-Admin-Key": ""}).status_code in (401, 403)


def test_all_enabled_builtin_services_manifests_pass_validation():
    repo_services_dir = Path(__file__).resolve().parents[2] / "services"
    config = json.loads((repo_services_dir / "builtin-services.json").read_text(encoding="utf-8"))
    enabled_entries = [item for item in config.get("services", []) if item.get("enabled", True)]
    assert enabled_entries, "builtin-services.json must define at least one enabled service"

    for entry in enabled_entries:
        service_id = entry["service_id"]
        service_dir = repo_services_dir / service_id
        manifest = plugin_manager.inspect_plugin_dir(service_dir)
        assert manifest["service_id"] == service_id
