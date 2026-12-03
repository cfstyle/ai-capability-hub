# -*- coding: utf-8 -*-
import asyncio
import json
import sqlite3
import sys
from pathlib import Path

import pytest

SERVICE_DIR = Path(__file__).resolve().parents[1]
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

import server  # noqa: E402


@pytest.fixture()
def sqlite_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_path = tmp_path / "bank_test.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE branch_kpi (
                branch_code TEXT PRIMARY KEY,
                branch_name TEXT NOT NULL,
                deposit_amt REAL NOT NULL,
                owner_mobile TEXT NOT NULL
            );
            INSERT INTO branch_kpi VALUES
                ('001', '营业部', 120.5, '13812345678'),
                ('002', '城南支行', 88.0, '13987654321'),
                ('003', '城北支行', 76.4, '13700001111');

            CREATE TABLE secret_audit (
                id INTEGER PRIMARY KEY,
                note TEXT
            );
            INSERT INTO secret_audit VALUES (1, 'internal-only');
            """
        )
        conn.commit()
    finally:
        conn.close()

    ds_cfg = {
        "test_sqlite": {
            "type": "sqlite",
            "path": str(db_path),
            "description": "单元测试SQLite库",
            "allowed_tables": ["branch_kpi"],
            "masked_columns": ["owner_mobile"],
        }
    }
    monkeypatch.setenv("MOCK_MODE", "false")
    monkeypatch.setenv("DB_DATASOURCES_JSON", json.dumps(ds_cfg, ensure_ascii=False))
    monkeypatch.setenv("DB_DEFAULT_MAX_ROWS", "2")
    monkeypatch.setenv("DB_HARD_MAX_ROWS", "5")
    monkeypatch.setenv("DB_SAMPLE_ROWS", "2")
    return db_path


def test_readonly_sql_validator() -> None:
    assert server.validate_readonly_sql("SELECT * FROM branch_kpi;") == "SELECT * FROM branch_kpi"
    cte_sql = "WITH top_b AS (SELECT * FROM branch_kpi) SELECT branch_name FROM top_b"
    assert server.validate_readonly_sql(cte_sql, allowed_tables=["branch_kpi"]) == cte_sql
    lit_sql = "SELECT 'a; DROP TABLE x' AS txt FROM branch_kpi WHERE branch_name = 'DELETE'"
    assert server.validate_readonly_sql(lit_sql, allowed_tables=["branch_kpi"]) == lit_sql

    bad_sqls = [
        "",
        "   ",
        "INSERT INTO branch_kpi VALUES ('004', '新支行', 10, '13000000000')",
        "UPDATE branch_kpi SET deposit_amt = 999",
        "DELETE FROM branch_kpi",
        "DROP TABLE branch_kpi",
        "ALTER TABLE branch_kpi ADD COLUMN x INT",
        "CREATE TABLE evil (id INT)",
        "TRUNCATE TABLE branch_kpi",
        "SELECT * FROM branch_kpi; DROP TABLE branch_kpi",
        "SELECT * INTO OUTFILE '/tmp/a.txt' FROM branch_kpi",
        "WITH c AS (SELECT 1) DELETE FROM branch_kpi",
    ]
    for bad in bad_sqls:
        with pytest.raises(server.QueryServiceError) as exc_info:
            server.validate_readonly_sql(bad, allowed_tables=["branch_kpi"])
        assert exc_info.value.error_code == "READONLY_VIOLATION"

    with pytest.raises(server.QueryServiceError):
        server.validate_readonly_sql("SELECT * FROM secret_audit", allowed_tables=["branch_kpi"])


def test_end_to_end_tools_and_masking(sqlite_env: Path) -> None:
    ds_res = asyncio.run(server.list_datasources())
    assert ds_res["ok"] is True
    assert ds_res["count"] == 1
    assert ds_res["datasources"][0]["datasource"] == "test_sqlite"
    assert "path" not in ds_res["datasources"][0]

    tbl_res = asyncio.run(server.list_tables("test_sqlite"))
    assert tbl_res["ok"] is True
    assert [t["table_name"] for t in tbl_res["tables"]] == ["branch_kpi"]

    desc_res = asyncio.run(server.describe_table("test_sqlite", "branch_kpi"))
    assert desc_res["ok"] is True
    assert len(desc_res["columns"]) == 4
    assert len(desc_res["sample_rows"]) == 2
    assert desc_res["sample_rows"][0]["owner_mobile"] == "138****5678"

    q_res = asyncio.run(
        server.execute_readonly_query(
            "test_sqlite",
            "SELECT branch_name, deposit_amt, owner_mobile FROM branch_kpi ORDER BY branch_code",
        )
    )
    assert q_res["ok"] is True
    assert q_res["row_count"] == 2
    assert q_res["truncated"] is True
    assert q_res["rows"][0]["branch_name"] == "营业部"
    assert q_res["rows"][0]["owner_mobile"] == "138****5678"

    deny_res = asyncio.run(server.execute_readonly_query("test_sqlite", "DELETE FROM branch_kpi"))
    assert deny_res["ok"] is False
    assert deny_res["error_code"] == "READONLY_VIOLATION"


def test_mock_mode_and_healthz(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOCK_MODE", "true")
    monkeypatch.setenv("DB_DATASOURCES_JSON", "{}")

    health_resp = asyncio.run(server.healthz(None))  # type: ignore[arg-type]
    assert health_resp.status_code == 200
    body = json.loads(health_resp.body.decode("utf-8"))
    assert body["status"] == "ok"
    assert body["datasources_count"] == 1

    q_res = asyncio.run(
        server.execute_readonly_query(
            "demo_bank",
            "SELECT branch_name, deposit_balance, loan_balance, manager_phone FROM branch_performance LIMIT 3",
        )
    )
    assert q_res["ok"] is True
    assert q_res["row_count"] == 3
    assert q_res["rows"][0]["manager_phone"] == "138****5601"


def test_sqlite_file_engine_is_strictly_readonly(sqlite_env: Path) -> None:
    """本地 SQLite 文件数据源应以 mode=ro&uri=true 打开：可读但写操作被底层阻断"""
    from sqlalchemy import text
    from sqlalchemy.exc import OperationalError

    svc = server.DatasourceManager()
    engine = svc._build_engine(
        "test_sqlite",
        {"type": "sqlite", "path": str(sqlite_env)},
        timeout_seconds=5,
    )
    try:
        with engine.connect() as conn:
            count = conn.execute(text("SELECT COUNT(*) FROM branch_kpi")).scalar_one()
            assert count == 3

            with pytest.raises(OperationalError):
                conn.execute(
                    text(
                        "INSERT INTO branch_kpi (branch_code, branch_name, deposit_amt, owner_mobile) "
                        "VALUES ('999', '非法写入', 0.0, '13000000000')"
                    )
                )
    finally:
        engine.dispose()


def test_multiple_datasources_list_and_query(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db1 = tmp_path / "ds_one.db"
    db2 = tmp_path / "ds_two.db"
    for path, table, val in ((db1, "t_alpha", "alpha_row"), (db2, "t_beta", "beta_row")):
        conn = sqlite3.connect(str(path))
        try:
            conn.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, label TEXT NOT NULL)")
            conn.execute(f"INSERT INTO {table} VALUES (1, ?)", (val,))
            conn.commit()
        finally:
            conn.close()

    ds_cfg = {
        "ds_alpha": {"type": "sqlite", "path": str(db1), "description": "一号库"},
        "ds_beta": {"type": "sqlite", "path": str(db2), "description": "二号库"},
    }
    monkeypatch.setenv("MOCK_MODE", "false")
    monkeypatch.setenv("DB_DATASOURCES_JSON", json.dumps(ds_cfg, ensure_ascii=False))

    listed = asyncio.run(server.list_datasources())
    assert listed["ok"] is True
    assert listed["count"] == 2
    assert {item["datasource"] for item in listed["datasources"]} == {"ds_alpha", "ds_beta"}

    res1 = asyncio.run(server.execute_readonly_query("ds_alpha", "SELECT label FROM t_alpha"))
    res2 = asyncio.run(server.execute_readonly_query("ds_beta", "SELECT label FROM t_beta"))
    assert res1["ok"] is True and res1["rows"][0]["label"] == "alpha_row"
    assert res2["ok"] is True and res2["rows"][0]["label"] == "beta_row"
