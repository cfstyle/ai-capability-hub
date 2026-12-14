"""测试 MCP 插件自助上传、预检与发布 API"""

import io
import json
import zipfile
import pytest
from fastapi.testclient import TestClient

from src.main import build_app


@pytest.fixture
def client(monkeypatch):
    from src.config import settings
    monkeypatch.setattr(settings, "admin_api_key", "test-admin-secret-key")
    app = build_app()
    with TestClient(app, headers={"X-Admin-Key": "test-admin-secret-key"}) as c:
        yield c


def _create_mock_zip(manifest: dict, server_code: str = "print('hello')", extra_files: dict = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        zf.writestr("server.py", server_code)
        if extra_files:
            for fname, content in extra_files.items():
                zf.writestr(fname, content)
    buf.seek(0)
    return buf.getvalue()


def test_download_template_zip(client: TestClient):
    """测试下载脚手架模板包"""
    resp = client.get("/api/v1/plugins/template/download")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/zip"
    assert "python-mcp-demo.zip" in resp.headers["content-disposition"]

    # 验证 zip 可读且包含核心文件
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        names = zf.namelist()
        assert "manifest.json" in names
        assert "server.py" in names
        assert "agent.md" in names


def test_inspect_valid_plugin_zip(client: TestClient):
    """测试合法插件包预检"""
    manifest = {
        "manifest_version": "1.0.0",
        "service_id": "test-mock-service",
        "name": "测试 Mock 服务",
        "version": "1.0.0",
        "description": "这是一个测试插件",
        "author": "tester",
        "port": 8000,
        "tools": [
            {"name": "query_test", "description": "测试查询", "risk_level": "L0"}
        ]
    }
    server_py = "from fastmcp import FastMCP\nmcp = FastMCP('test')\n"
    zip_bytes = _create_mock_zip(manifest, server_py)

    resp = client.post(
        "/api/v1/plugins/inspect",
        files={"file": ("test-plugin.zip", zip_bytes, "application/zip")},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["valid"] is True
    assert data["service_id"] == "test-mock-service"
    assert data["name"] == "测试 Mock 服务"
    assert len(data["tools"]) == 1


def test_inspect_invalid_plugin_zip_missing_server(client: TestClient):
    """测试缺少 server.py 的非法包"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("manifest.json", json.dumps({"service_id": "bad-plugin"}))
    buf.seek(0)

    resp = client.post(
        "/api/v1/plugins/inspect",
        files={"file": ("bad.zip", buf.getvalue(), "application/zip")},
    )
    assert resp.status_code == 400
    assert "缺少核心入口文件" in resp.json()["detail"]


def test_inspect_invalid_service_id(client: TestClient):
    """测试 service_id 不合规"""
    manifest = {
        "service_id": "123_INVALID",
        "name": "非法ID",
    }
    zip_bytes = _create_mock_zip(manifest)
    resp = client.post(
        "/api/v1/plugins/inspect",
        files={"file": ("bad_id.zip", zip_bytes, "application/zip")},
    )
    assert resp.status_code == 400
    assert "不合规" in resp.json()["detail"]


def test_inspect_plugin_zip_quickstart_warning(client: TestClient):
    """测试缺失 QUICKSTART.md 时返回友好提示警告，但不阻断预检"""
    manifest = {
        "manifest_version": "1.0.0",
        "service_id": "legacy-no-quickstart",
        "name": "老包兼容测试",
        "version": "1.0.0",
        "tools": [],
    }
    server_py = "from fastmcp import FastMCP\nmcp = FastMCP('legacy')\n"

    # 1. 缺失 QUICKSTART.md -> valid=True 且包含警告
    zip_without = _create_mock_zip(manifest, server_py)
    resp1 = client.post(
        "/api/v1/plugins/inspect",
        files={"file": ("legacy.zip", zip_without, "application/zip")},
    )
    assert resp1.status_code == 200
    data1 = resp1.json()
    assert data1["valid"] is True
    assert any("QUICKSTART.md" in w for w in data1["warnings"])

    # 2. 包含 QUICKSTART.md -> valid=True 且无警告
    zip_with = _create_mock_zip(
        manifest,
        server_py,
        extra_files={"QUICKSTART.md": "# 快速上手\n> 示例问法\n"},
    )
    resp2 = client.post(
        "/api/v1/plugins/inspect",
        files={"file": ("modern.zip", zip_with, "application/zip")},
    )
    assert resp2.status_code == 200
    data2 = resp2.json()
    assert data2["valid"] is True
    assert data2["warnings"] == []


def test_extract_plugin_atomic_replace_removes_stale_files(tmp_path):
    """同一 service_id 覆盖解压新版 ZIP 时，应彻底删除旧版残留文件且无临时/备份目录残留"""
    from src.gateway.plugin_manager import PluginManager

    pm = PluginManager(services_dir=tmp_path)
    service_id = "atomic-demo"
    v1_zip = _create_mock_zip(
        {"service_id": service_id, "name": "Atomic Demo", "version": "1.0.0", "tools": []},
        server_code="VERSION = '1.0.0'\n",
        extra_files={
            "legacy_helper.py": "LEGACY = True\n",
            "old_pkg/obsolete.py": "OLD = True\n",
        },
    )
    target_dir, _ = pm.extract_plugin(v1_zip, service_id)
    assert (target_dir / "legacy_helper.py").is_file()
    assert (target_dir / "old_pkg" / "obsolete.py").is_file()

    v2_zip = _create_mock_zip(
        {"service_id": service_id, "name": "Atomic Demo", "version": "2.0.0", "tools": []},
        server_code="VERSION = '2.0.0'\n",
        extra_files={"new_module.py": "NEW = True\n"},
    )
    target_dir_v2, manifest_v2 = pm.extract_plugin(v2_zip, service_id)
    assert target_dir_v2 == target_dir
    assert manifest_v2["version"] == "2.0.0"
    assert not (target_dir / "legacy_helper.py").exists()
    assert not (target_dir / "old_pkg").exists()
    assert (target_dir / "new_module.py").is_file()
    assert (target_dir / "server.py").read_text(encoding="utf-8") == "VERSION = '2.0.0'\n"
    assert [p.name for p in tmp_path.iterdir()] == [service_id]


def test_extract_plugin_invalid_zip_preserves_existing_directory(tmp_path, monkeypatch):
    """覆盖发布包含保留路径/路径穿越/切换失败的包时，原服务目录必须完好且无临时目录残留"""
    import os
    from src.gateway.plugin_manager import PluginManager, PluginValidationError

    pm = PluginManager(services_dir=tmp_path)
    service_id = "safe-demo"
    v1_zip = _create_mock_zip(
        {"service_id": service_id, "name": "Safe Demo", "version": "1.0.0", "tools": []},
        server_code="ORIGINAL = True\n",
        extra_files={"keep_me.py": "KEEP = True\n"},
    )
    target_dir, _ = pm.extract_plugin(v1_zip, service_id)

    # 1. 包含保留运行时文件 .pid
    pid_zip = _create_mock_zip(
        {"service_id": service_id, "name": "Safe Demo", "version": "2.0.0", "tools": []},
        server_code="BROKEN = True\n",
        extra_files={".pid": "99999"},
    )
    with pytest.raises(PluginValidationError):
        pm.extract_plugin(pid_zip, service_id)
    assert (target_dir / "keep_me.py").is_file()
    assert (target_dir / "server.py").read_text(encoding="utf-8") == "ORIGINAL = True\n"
    assert [p.name for p in tmp_path.iterdir()] == [service_id]

    # 2. 包含路径穿越 ../escape.txt
    traversal_zip = _create_mock_zip(
        {"service_id": service_id, "name": "Safe Demo", "version": "2.0.0", "tools": []},
        server_code="BROKEN = True\n",
        extra_files={"../escape.txt": "evil"},
    )
    with pytest.raises(PluginValidationError):
        pm.extract_plugin(traversal_zip, service_id)
    assert (target_dir / "keep_me.py").is_file()
    assert not (tmp_path / "escape.txt").exists()
    assert [p.name for p in tmp_path.iterdir()] == [service_id]

    # 3. 模拟 os.replace 第二步失败时的自动回滚
    real_replace = os.replace
    calls = 0

    def failing_second_replace(src, dst):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("simulated atomic swap failure")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", failing_second_replace)
    v2_zip = _create_mock_zip(
        {"service_id": service_id, "name": "Safe Demo", "version": "2.0.0", "tools": []},
        server_code="NEW = True\n",
    )
    with pytest.raises(OSError, match="simulated atomic swap failure"):
        pm.extract_plugin(v2_zip, service_id)
    assert (target_dir / "keep_me.py").is_file()
    assert (target_dir / "server.py").read_text(encoding="utf-8") == "ORIGINAL = True\n"
    assert [p.name for p in tmp_path.iterdir()] == [service_id]


def test_publish_plugin_stops_existing_before_extract(tmp_path, monkeypatch):
    """通过 /plugins/publish 覆盖发布时，应先停旧进程再原子替换目录并清理旧文件"""
    from src.api import router as api_router
    from src.config import settings
    from src.gateway.plugin_manager import plugin_manager
    from src.registry.models import ServiceRestartResponse, ServiceStatus

    monkeypatch.setenv("HUB_DATABASE_URL", f"sqlite:///{(tmp_path / 'hub.db').as_posix()}")
    monkeypatch.setenv("HUB_AUTO_SYNC_BUILTIN_SERVICES", "false")
    monkeypatch.setattr(settings, "admin_api_key", "test-admin-secret-key")
    services_dir = tmp_path / "services"
    services_dir.mkdir()
    monkeypatch.setattr(plugin_manager, "services_dir", services_dir)

    events: list[str] = []
    real_stop = plugin_manager.stop_service
    real_extract = plugin_manager.extract_plugin

    def traced_stop(sid: str):
        events.append(f"stop:{sid}")
        return real_stop(sid)

    def traced_extract(zb: bytes, sid: str):
        events.append(f"extract:{sid}")
        return real_extract(zb, sid)

    async def fake_restart(store, aggregator, svc):
        events.append(f"restart:{svc.id}")
        return ServiceRestartResponse(
            service_id=svc.id,
            success=True,
            status=ServiceStatus.ACTIVE,
            endpoint_url="http://127.0.0.1:9999/mcp",
            applied_env_config_version=svc.env_config_version,
            needs_restart=False,
            message="ok",
        )

    monkeypatch.setattr(plugin_manager, "stop_service", traced_stop)
    monkeypatch.setattr(plugin_manager, "extract_plugin", traced_extract)
    monkeypatch.setattr(api_router, "restart_managed_service", fake_restart)

    service_id = "republish-demo"
    v1_zip = _create_mock_zip(
        {"service_id": service_id, "name": "Republish Demo", "version": "1.0.0", "tools": []},
        server_code="print('v1')",
        extra_files={"legacy_helper.py": "OLD = 1"},
    )
    v2_zip = _create_mock_zip(
        {"service_id": service_id, "name": "Republish Demo", "version": "2.0.0", "tools": []},
        server_code="print('v2')",
        extra_files={"new_module.py": "NEW = 2"},
    )

    with TestClient(build_app(), headers={"X-Admin-Key": "test-admin-secret-key"}) as c:
        r1 = c.post("/api/v1/plugins/publish", files={"file": ("v1.zip", v1_zip, "application/zip")})
        assert r1.status_code == 200, r1.text
        assert (services_dir / service_id / "legacy_helper.py").is_file()

        events.clear()
        r2 = c.post("/api/v1/plugins/publish", files={"file": ("v2.zip", v2_zip, "application/zip")})
        assert r2.status_code == 200, r2.text
        assert r2.json()["version"] == "2.0.0"

    assert events == [f"stop:{service_id}", f"extract:{service_id}", f"restart:{service_id}"]
    assert not (services_dir / service_id / "legacy_helper.py").exists()
    assert (services_dir / service_id / "new_module.py").is_file()
    assert [p.name for p in services_dir.iterdir()] == [service_id]


def test_inspect_rejects_mcp_server_fallback_anywhere(tmp_path):
    """静态门禁应通过 AST 拦截任何子模块或回退分支中的 mcp.server.fastmcp / mcpserver 导入"""
    from src.gateway.plugin_manager import PluginManager, PluginValidationError

    pm = PluginManager(services_dir=tmp_path)
    manifest = {"service_id": "strict-fastmcp-test", "name": "Strict Test", "version": "1.0.0", "tools": []}

    fallback_zip = _create_mock_zip(
        manifest,
        server_code=(
            "try:\n"
            "    from fastmcp import FastMCP\n"
            "except ImportError:\n"
            "    from mcp.server.fastmcp import FastMCP\n"
            "mcp = FastMCP('strict')\n"
        ),
    )
    with pytest.raises(PluginValidationError, match="mcp\\.server\\.fastmcp"):
        pm.inspect_plugin_zip(fallback_zip)

    submodule_zip = _create_mock_zip(
        manifest,
        server_code="from fastmcp import FastMCP\nmcp = FastMCP('strict')\n",
        extra_files={"engine.py": "from mcp.server.mcpserver import MCPServer\n"},
    )
    with pytest.raises(PluginValidationError, match="engine\\.py"):
        pm.inspect_plugin_zip(submodule_zip)

    comment_only_zip = _create_mock_zip(
        manifest,
        server_code="# 禁止 mcp.server.fastmcp\nfrom fastmcp import FastMCP\nmcp = FastMCP('strict')\n",
        extra_files={"QUICKSTART.md": "# demo\n"},
    )
    res = pm.inspect_plugin_zip(comment_only_zip)
    assert res["valid"] is True
