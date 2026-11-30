import asyncio
import io
import json
import sqlite3
import zipfile

import httpx
import pytest
from fastapi.testclient import TestClient

from src.gateway.plugin_manager import PluginManager, PluginValidationError, plugin_manager
from src.governance.crypto import decrypt_secret_value, reset_fernet_cache
from src.main import build_app
from src.registry.store import RegistryStore


SERVICE = "env-fixture"
PATH = f"/api/v1/services/{SERVICE}"
FIELDS = [
    {"key": "FIXTURE_NAME", "label": "名称", "default": "default-name"},
    {"key": "FIXTURE_SECRET", "label": "密钥", "type": "password", "required": True},
    {"key": "FIXTURE_ON", "label": "开关", "type": "boolean", "default": "false"},
]

# Deliberately synthetic values. The service reports a match as a boolean to avoid exposing it.
SERVER = """
import os
from fastmcp import FastMCP
from starlette.responses import JSONResponse

mcp = FastMCP("fixture")

@mcp.custom_route("/healthz", methods=["GET"])
async def health(request):
    return JSONResponse({
        "name": os.environ.get("FIXTURE_NAME"),
        "enabled": os.environ.get("FIXTURE_ON"),
        "secret_present": bool(os.environ.get("FIXTURE_SECRET")),
        "hub_key_inherited": "HUB_INTERNAL_SERVICE_SECRET" in os.environ,
    })

@mcp.tool()
def ping() -> str:
    return "pong"

if __name__ == "__main__":
    if os.environ.get("FIXTURE_NAME") == "fail-on-boot":
        raise SystemExit(42)
    mcp.run(transport="http", host=os.environ["MCP_HOST"], port=int(os.environ["MCP_PORT"]))
"""


def plugin_zip(fields=None):
    manifest = {"service_id": SERVICE, "name": "Env fixture"}
    if fields is not None:
        manifest["env_schema"] = fields
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        archive.writestr("server.py", SERVER)
    return {"file": ("fixture.zip", data.getvalue(), "application/zip")}


@pytest.fixture()
def app_factory(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_DATABASE_URL", f"sqlite:///{(tmp_path / 'test.db').as_posix()}")
    monkeypatch.setenv("HUB_ENV", "development")
    monkeypatch.setenv("HUB_ADMIN_API_KEY", "fixture-admin-only")
    monkeypatch.setenv("HUB_UPSTREAM_SERVICES", "[]")
    monkeypatch.setenv("HUB_INTERNAL_SERVICE_SECRET", "fixture-internal-only")
    monkeypatch.setenv("FASTMCP_CHECK_FOR_UPDATES", "off")
    directory = tmp_path / "plugins"
    directory.mkdir()
    monkeypatch.setattr(plugin_manager, "services_dir", directory)
    monkeypatch.setattr("src.gateway.plugin_manager.STARTUP_TIMEOUT_SECONDS", 60)
    reset_fernet_cache()
    yield lambda: TestClient(build_app(), headers={"X-Admin-Key": "fixture-admin-only"})
    reset_fernet_cache()


def assert_runtime(client, name):
    service = client.get(PATH).json()
    health = httpx.get(service["endpoint_url"].replace("/mcp", "/healthz"), trust_env=False, timeout=3)
    assert health.json() == {
        "name": name, "enabled": "false", "secret_present": True, "hub_key_inherited": False,
    }


@pytest.mark.parametrize("field", [
    {"key": "unsafe-lower", "label": "a"},
    {"key": "PATH", "label": "a"},
    {"key": "MCP_PORT", "label": "a"},
    {"key": "HUB_CREDENTIAL_ENCRYPTION_KEY", "label": "a"},
    {"key": "SAFE_KEY", "label": "a", "type": "password", "default": "synthetic-should-not-echo"},
    {"key": "SAFE_KEY", "label": "a", "type": "select", "options": ["X"], "default": "Y"},
])
def test_preflight_rejects_invalid_env_schema(tmp_path, field):
    manager = PluginManager(tmp_path)
    with pytest.raises(PluginValidationError, match="env_schema") as error:
        manager.inspect_plugin_zip(plugin_zip([field])["file"][1])
    assert "synthetic-should-not-echo" not in str(error.value)


def test_preflight_compatible_and_normalizes_password(tmp_path):
    manager = PluginManager(tmp_path)
    assert manager.inspect_plugin_zip(plugin_zip()["file"][1])["env_schema"] == []
    assert manager.inspect_plugin_zip(plugin_zip(FIELDS)["file"][1])["env_schema"][1]["secret"] is True
    with pytest.raises(PluginValidationError, match="env_schema"):
        manager.inspect_plugin_zip(plugin_zip(FIELDS + FIELDS)["file"][1])


def test_encrypted_config_live_restart_and_recovery(app_factory, tmp_path):
    synthetic = "fixture-value-long-not-real"
    with app_factory() as client:
        missing = client.post("/api/v1/plugins/publish", files=plugin_zip(FIELDS))
        assert missing.status_code == 422
        assert client.get(PATH).status_code == 404

        publish = client.post(
            "/api/v1/plugins/publish", files=plugin_zip(FIELDS),
            data={"env_config": json.dumps({"items": [{"key": "FIXTURE_SECRET", "value": synthetic}]})},
        )
        assert publish.status_code == 200, publish.text
        assert publish.json()["runtime_mode"] == "managed_process"
        assert publish.json()["env_config_version"] == publish.json()["applied_env_config_version"] == 1
        assert_runtime(client, "default-name")
        cfg = client.get(f"{PATH}/env-config")
        secret = next(item for item in cfg.json()["items"] if item["key"] == "FIXTURE_SECRET")
        assert secret["has_value"] and secret["masked_value"] == "******" and "value" not in secret
        assert synthetic not in cfg.text
        with sqlite3.connect(tmp_path / "test.db") as db:
            plain, cipher = db.execute(
                "SELECT value_plain, value_encrypted FROM service_env_configs WHERE env_key = 'FIXTURE_SECRET'"
            ).fetchone()
            assert plain == "" and cipher != synthetic and decrypt_secret_value(cipher) == synthetic

        malformed = client.put(f"{PATH}/env-config", json={"items": [{"value": synthetic}]})
        assert malformed.status_code == 422 and synthetic not in malformed.text
        invalid = client.put(f"{PATH}/env-config", json={"items": [
            {"key": "FIXTURE_NAME", "value": "must-not-commit"}, {"key": "FIXTURE_ON", "value": "invalid"},
        ]})
        assert invalid.status_code == 422
        after_invalid = client.get(f"{PATH}/env-config").json()
        assert after_invalid["env_config_version"] == 1
        assert next(item for item in after_invalid["items"] if item["key"] == "FIXTURE_NAME")["has_value"] is False

        updated = client.put(f"{PATH}/env-config", json={"items": [{"key": "FIXTURE_NAME", "value": "edited"}]})
        assert updated.json()["needs_restart"] is True
        assert_runtime(client, "default-name")
        restarted = client.post(f"{PATH}/restart")
        assert restarted.json()["success"] and not restarted.json()["needs_restart"]
        assert_runtime(client, "edited")

        failed_restart = client.put(f"{PATH}/env-config", json={
            "items": [{"key": "FIXTURE_NAME", "value": "fail-on-boot"}], "restart_after_save": True,
        }).json()
        assert not failed_restart["restart"]["success"]
        assert failed_restart["needs_restart"]
        assert failed_restart["applied_env_config_version"] < failed_restart["env_config_version"]

        rollback_to_default = client.put(f"{PATH}/env-config", json={
            "delete_keys": ["FIXTURE_NAME"], "restart_after_save": True,
        }).json()
        assert rollback_to_default["restart"]["success"]
        assert_runtime(client, "default-name")
        assert client.put(f"{PATH}/env-config", json={
            "items": [{"key": "FIXTURE_NAME", "value": "from-recovery"}],
        }).json()["needs_restart"]

    assert not plugin_manager.is_service_running(SERVICE)
    with app_factory() as restarted_hub:
        assert_runtime(restarted_hub, "from-recovery")
        assert restarted_hub.get(PATH).json()["needs_restart"] is False
        assert restarted_hub.put(f"{PATH}/status", json={"status": "inactive"}).status_code == 200

    with app_factory() as restarted_hub:
        assert restarted_hub.get(PATH).json()["status"] == "inactive"
        assert not plugin_manager.is_service_running(SERVICE)


def test_admin_boundary_and_production_encryption_block(app_factory, monkeypatch):
    with app_factory() as client:
        publish = client.post("/api/v1/plugins/publish", files=plugin_zip([
            {"key": "OPTIONAL_SECRET", "label": "密钥", "secret": True},
        ]))
        assert publish.status_code == 200, publish.text
        assert client.get(f"{PATH}/env-config", headers={"X-Admin-Key": "incorrect"}).status_code == 403
        assert client.post(f"{PATH}/restart", headers={"X-Admin-Key": "incorrect"}).status_code == 403
        monkeypatch.setenv("HUB_ENV", "production")
        monkeypatch.delenv("HUB_CREDENTIAL_ENCRYPTION_KEY", raising=False)
        reset_fernet_cache()
        payload = {"items": [{"key": "OPTIONAL_SECRET", "value": "synthetic-prod-fixture"}]}
        denied = client.put(f"{PATH}/env-config", json=payload)
        assert denied.status_code == 503 and "synthetic-prod-fixture" not in denied.text
        assert client.get(f"{PATH}/env-config").json()["items"][0]["has_value"] is False


def test_legacy_registry_migration_is_idempotent(tmp_path):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE services (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT DEFAULT '',
                endpoint_url TEXT NOT NULL, version TEXT DEFAULT '0.0.0', owner TEXT DEFAULT '',
                status TEXT DEFAULT 'active', created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            INSERT INTO services(id, name, endpoint_url, created_at, updated_at)
            VALUES ('legacy', 'Legacy', 'http://127.0.0.1:8090/mcp', '2026-01-01', '2026-01-01');
        """)

    async def check():
        store = RegistryStore(str(path))
        await store.init_db()
        await store.init_db()
        legacy = await store.get_service("legacy")
        assert legacy is not None and legacy.runtime_mode == "remote" and legacy.env_schema == []
        assert legacy.env_config_version == legacy.applied_env_config_version == 0
        assert not legacy.needs_restart
        with pytest.raises(ValueError, match="远程服务"):
            await store.get_service_env_config("legacy")

    asyncio.run(check())
