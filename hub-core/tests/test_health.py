"""基础健康检查测试"""

from fastapi.testclient import TestClient

from src.main import app

client = TestClient(app)


def test_healthz_returns_200():
    """GET /healthz 应返回 200 和 status ok"""
    response = client.get("/healthz")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"


def test_readyz_returns_200():
    """GET /readyz 应返回 200"""
    response = client.get("/readyz")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ready"


def test_registry_store_sqlite_wal_and_busy_timeout(tmp_path):
    """验证 RegistryStore SQLite 连接默认启用 WAL 模式与 busy_timeout >= 5000"""
    from src.registry.store import RegistryStore

    store = RegistryStore(db_path=str(tmp_path / "hub_wal_check.db"))
    with store._get_connection() as conn:
        journal_mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        busy_timeout = conn.execute("PRAGMA busy_timeout;").fetchone()[0]
        assert str(journal_mode).lower() == "wal"
        assert int(busy_timeout) >= 5000
