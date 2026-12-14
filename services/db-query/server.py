# -*- coding: utf-8 -*-
"""
多源数据库受控只读查询 MCP 服务 (db-query v1.0.0)
支持: SQLite / MySQL / GoldenDB / GBase 8a / GBase 8c
协议: FastMCP + streamable-http, GET /healthz
"""

from __future__ import annotations

import asyncio
import datetime
import decimal
import hashlib
import importlib.util
import json
import logging
import math
import os
import re
import sqlite3
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_request
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DatabaseError, InterfaceError, OperationalError, ProgrammingError
from starlette.requests import Request
from starlette.responses import JSONResponse

SERVICE_VERSION = "1.0.2"
MCP_HOST = os.getenv("MCP_HOST", "127.0.0.1")
MCP_PORT = int(os.getenv("MCP_PORT", "8000"))
MCP_SERVICE_NAME = os.getenv("MCP_SERVICE_NAME", "db-query")

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
)
logger = logging.getLogger(MCP_SERVICE_NAME)

SUPPORTED_DB_TYPES = {
    "sqlite",
    "mysql",
    "goldendb",
    "gbase",
    "gbase8a",
    "gbase8c",
    "postgresql",
    "postgres",
}

ALLOWED_START_KEYWORDS = {"SELECT", "WITH", "SHOW", "DESC", "DESCRIBE", "EXPLAIN"}

FORBIDDEN_KEYWORDS = {
    "INSERT",
    "UPDATE",
    "DELETE",
    "DROP",
    "ALTER",
    "CREATE",
    "TRUNCATE",
    "REPLACE",
    "MERGE",
    "UPSERT",
    "GRANT",
    "REVOKE",
    "COMMIT",
    "ROLLBACK",
    "SAVEPOINT",
    "SET",
    "CALL",
    "EXEC",
    "EXECUTE",
    "OUTFILE",
    "DUMPFILE",
    "LOAD",
    "COPY",
    "LOCK",
    "UNLOCK",
    "ATTACH",
    "DETACH",
    "PRAGMA",
    "VACUUM",
    "REINDEX",
    "ANALYZE",
    "HANDLER",
    "RENAME",
    "COMMENT",
}

SAFE_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*(\.[A-Za-z_][A-Za-z0-9_$]*)?$")


class QueryServiceError(Exception):
    """结构化业务异常，映射到 ACH 标准错误码。"""

    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message


def _parse_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(value: Any, default: int, minimum: int = 0, maximum: int = 10000) -> int:
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def _get_settings() -> dict[str, Any]:
    default_max_rows = _parse_int(os.getenv("DB_DEFAULT_MAX_ROWS"), 100, minimum=1, maximum=2000)
    hard_max_rows = _parse_int(os.getenv("DB_HARD_MAX_ROWS"), 500, minimum=1, maximum=5000)
    if default_max_rows > hard_max_rows:
        default_max_rows = hard_max_rows
    return {
        "default_max_rows": default_max_rows,
        "hard_max_rows": hard_max_rows,
        "timeout_seconds": _parse_int(os.getenv("DB_QUERY_TIMEOUT_SECONDS"), 15, minimum=1, maximum=120),
        "sample_rows": _parse_int(os.getenv("DB_SAMPLE_ROWS"), 3, minimum=0, maximum=20),
        "mock_mode": _parse_bool(os.getenv("MOCK_MODE"), False),
        "raw_datasources": os.getenv("DB_DATASOURCES_JSON", "{}"),
    }


def _extract_user_id() -> str:
    """从 ACH 网关透传的 X-Hub-User-Id 请求头获取操作工号（绝不读取 Authorization）。"""
    try:
        request = get_http_request()
    except RuntimeError:
        return "local-test"
    return request.headers.get("x-hub-user-id", "").strip() or "unknown"



# ---------------------------------------------------------------------------
# 纯 Python 只读 SQL 词法分析与白名单守卫
# ---------------------------------------------------------------------------


def _tokenize_sql(sql: str) -> list[tuple[str, str]]:
    """
    将 SQL 拆分为 (token_type, value) 序列：
    - 剥离 --、# 单行注释与 /* ... */ 块注释
    - 保留单引号/双引号/反引号字面量，防止字符串内的分号或关键字误判
    - 返回非空白 token: ('WORD', ...), ('STRING', ...), ('IDENT', ...), ('SYMBOL', ...)
    """
    tokens: list[tuple[str, str]] = []
    n = len(sql)
    i = 0

    while i < n:
        ch = sql[i]

        # 空白字符
        if ch.isspace():
            i += 1
            continue

        # -- 单行注释
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            i += 2
            while i < n and sql[i] not in ("\n", "\r"):
                i += 1
            continue

        # # 单行注释 (MySQL/GoldenDB/GBase 8a)
        if ch == "#":
            i += 1
            while i < n and sql[i] not in ("\n", "\r"):
                i += 1
            continue

        # /* ... */ 块注释
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            end_idx = sql.find("*/", i + 2)
            if end_idx == -1:
                raise QueryServiceError("READONLY_VIOLATION", "SQL 存在未闭合的块注释。")
            i = end_idx + 2
            continue

        # 单引号字符串
        if ch == "'":
            i += 1
            buf: list[str] = []
            closed = False
            while i < n:
                c = sql[i]
                if c == "\\" and i + 1 < n:
                    buf.append(sql[i + 1])
                    i += 2
                    continue
                if c == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        buf.append("'")
                        i += 2
                        continue
                    closed = True
                    i += 1
                    break
                buf.append(c)
                i += 1
            if not closed:
                raise QueryServiceError("READONLY_VIOLATION", "SQL 存在未闭合的单引号字符串。")
            tokens.append(("STRING", "".join(buf)))
            continue

        # 双引号或反引号标识符
        if ch in ('"', "`"):
            quote = ch
            i += 1
            buf = []
            closed = False
            while i < n:
                c = sql[i]
                if c == quote:
                    if i + 1 < n and sql[i + 1] == quote:
                        buf.append(quote)
                        i += 2
                        continue
                    closed = True
                    i += 1
                    break
                buf.append(c)
                i += 1
            if not closed:
                raise QueryServiceError("READONLY_VIOLATION", f"SQL 存在未闭合的 {quote} 标识符。")
            tokens.append(("IDENT", "".join(buf)))
            continue

        # 标识符 / 关键字
        if ch.isalpha() or ch == "_":
            start = i
            while i < n and (sql[i].isalnum() or sql[i] in ("_", "$")):
                i += 1
            tokens.append(("WORD", sql[start:i]))
            continue

        # 数字字面量
        if ch.isdigit():
            start = i
            while i < n and (sql[i].isdigit() or sql[i] == "."):
                i += 1
            tokens.append(("NUMBER", sql[start:i]))
            continue

        # 符号
        tokens.append(("SYMBOL", ch))
        i += 1

    return tokens


def _extract_cte_and_tables(tokens: list[tuple[str, str]]) -> tuple[set[str], set[str]]:
    """提取 WITH 定义的 CTE 名称，以及 FROM / JOIN 引用的物理表名（小写）。"""
    cte_names: set[str] = set()
    tables: set[str] = set()
    n = len(tokens)

    # 提取 WITH cte1 AS (...), cte2 AS (...)
    if n >= 3 and tokens[0][0] == "WORD" and tokens[0][1].upper() == "WITH":
        idx = 1
        if idx < n and tokens[idx][0] == "WORD" and tokens[idx][1].upper() == "RECURSIVE":
            idx += 1
        depth = 0
        expecting_cte_name = True
        while idx < n:
            ttype, val = tokens[idx]
            if ttype == "SYMBOL" and val == "(":
                depth += 1
            elif ttype == "SYMBOL" and val == ")":
                depth = max(0, depth - 1)
                if depth == 0:
                    if idx + 1 < n and tokens[idx + 1] == ("SYMBOL", ","):
                        expecting_cte_name = True
                        idx += 2
                        continue
                    break
            elif depth == 0 and expecting_cte_name and ttype in ("WORD", "IDENT"):
                cte_names.add(val.lower())
                expecting_cte_name = False
            idx += 1

    # 提取 FROM / JOIN 后紧跟的表名
    i = 0
    while i < n:
        ttype, val = tokens[i]
        if ttype == "WORD" and val.upper() in {"FROM", "JOIN"}:
            j = i + 1
            if j < n and tokens[j] == ("SYMBOL", "("):
                i += 1
                continue
            parts: list[str] = []
            while j < n and tokens[j][0] in ("WORD", "IDENT"):
                parts.append(tokens[j][1])
                j += 1
                if j + 1 < n and tokens[j] == ("SYMBOL", ".") and tokens[j + 1][0] in ("WORD", "IDENT"):
                    j += 1
                else:
                    break
            if parts:
                full_name = ".".join(parts).lower()
                if full_name not in cte_names:
                    tables.add(full_name)
        i += 1

    return cte_names, tables


def validate_readonly_sql(sql: str, allowed_tables: list[str] | None = None) -> str:
    """
    校验 SQL 必须为单条只读语句；若配置了 allowed_tables 则校验表白名单。
    返回去除首尾空白与末尾分号后的可执行 SQL。
    """
    if not sql or not sql.strip():
        raise QueryServiceError("READONLY_VIOLATION", "SQL 语句不能为空。")

    tokens = _tokenize_sql(sql)
    if not tokens:
        raise QueryServiceError("READONLY_VIOLATION", "SQL 语句未包含有效执行内容。")

    # 拒绝多语句执行（仅允许末尾存在一个可选分号）
    for idx, (ttype, val) in enumerate(tokens):
        if ttype == "SYMBOL" and val == ";":
            if idx != len(tokens) - 1:
                raise QueryServiceError("READONLY_VIOLATION", "安全策略禁止一次执行多条 SQL 语句（检测到中间分号）。")

    first_type, first_val = tokens[0]
    if first_type != "WORD" or first_val.upper() not in ALLOWED_START_KEYWORDS:
        raise QueryServiceError(
            "READONLY_VIOLATION",
            f"仅允许执行只读查询语句（{', '.join(sorted(ALLOWED_START_KEYWORDS))}），当前语句被拒绝。",
        )

    # 全文扫描禁止的写/DDL/系统命令关键字（仅检查 WORD，不误伤带引号字段名）
    for idx, (ttype, val) in enumerate(tokens):
        if ttype != "WORD":
            continue
        upper_kw = val.upper()
        if upper_kw in FORBIDDEN_KEYWORDS:
            raise QueryServiceError(
                "READONLY_VIOLATION",
                f"检测到受限 SQL 关键字 `{upper_kw}`，只读查询工具已拒绝执行。",
            )
        # 拦截 SELECT ... INTO new_table / OUTFILE
        if upper_kw == "INTO":
            prev_word = tokens[idx - 1][1].upper() if idx > 0 and tokens[idx - 1][0] == "WORD" else ""
            if prev_word not in {"CAST", "CONVERT"}:
                raise QueryServiceError("READONLY_VIOLATION", "安全策略禁止使用 SELECT ... INTO 写表或导出文件。")

    # 若首词为 WITH，确认顶层主查询是 SELECT
    if first_val.upper() == "WITH":
        depth = 0
        found_main_select = False
        for ttype, val in tokens[1:]:
            if ttype == "SYMBOL" and val == "(":
                depth += 1
            elif ttype == "SYMBOL" and val == ")":
                depth = max(0, depth - 1)
            elif depth == 0 and ttype == "WORD" and val.upper() == "SELECT":
                found_main_select = True
                break
        if not found_main_select:
            raise QueryServiceError("READONLY_VIOLATION", "WITH 公用表表达式主查询必须为 SELECT。")

    # 表白名单校验
    if allowed_tables:
        normalized_allow = {t.strip().lower() for t in allowed_tables if t and t.strip()}
        bare_allow = {t.split(".")[-1] for t in normalized_allow}
        _, referenced_tables = _extract_cte_and_tables(tokens)
        for tbl in referenced_tables:
            bare_tbl = tbl.split(".")[-1]
            if tbl not in normalized_allow and bare_tbl not in bare_allow:
                raise QueryServiceError(
                    "READONLY_VIOLATION",
                    f"数据表 `{tbl}` 不在当前数据源的允许访问白名单中。",
                )

    cleaned = sql.strip()
    if cleaned.endswith(";"):
        cleaned = cleaned[:-1].rstrip()
    return cleaned


def _validate_identifier(name: str, label: str = "表名") -> str:
    cleaned = (name or "").strip().strip("`\"")
    if not cleaned or not SAFE_IDENTIFIER_RE.match(cleaned):
        raise QueryServiceError("READONLY_VIOLATION", f"非法的{label}格式: `{name}`。")
    return cleaned


# ---------------------------------------------------------------------------
# 结果脱敏与 JSON 安全序列化
# ---------------------------------------------------------------------------


def _mask_value(val: Any) -> Any:
    if val is None:
        return None
    s = str(val)
    length = len(s)
    if length == 0:
        return s
    if length <= 2:
        return s[0] + "*"
    if length <= 6:
        return s[0] + ("*" * (length - 2)) + s[-1]
    if length <= 11:
        return s[:3] + ("*" * (length - 7)) + s[-4:]
    return s[:4] + ("*" * min(8, length - 8)) + s[-4:]


def _serialize_cell(val: Any, mask: bool = False, max_cell_len: int = 2000) -> Any:
    if val is None:
        return None
    if mask:
        return _mask_value(val)
    if isinstance(val, bool):
        return val
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        if math.isnan(val) or math.isinf(val):
            return None
        return val
    if isinstance(val, decimal.Decimal):
        if not val.is_finite():
            return None
        if val == val.to_integral_value():
            return int(val)
        return float(val)
    if isinstance(val, (datetime.datetime, datetime.date, datetime.time)):
        return val.isoformat()
    if isinstance(val, uuid.UUID):
        return str(val)
    if isinstance(val, (bytes, bytearray, memoryview)):
        raw = bytes(val)
        try:
            text_val = raw.decode("utf-8")
        except UnicodeDecodeError:
            text_val = f"<bytes:{len(raw)}>"
        return text_val[:max_cell_len] + ("...[truncated]" if len(text_val) > max_cell_len else "")
    text_val = str(val)
    if len(text_val) > max_cell_len:
        return text_val[:max_cell_len] + "...[truncated]"
    return text_val


# ---------------------------------------------------------------------------
# 多数据库适配器与连接池管理
# ---------------------------------------------------------------------------


class DatasourceManager:
    """管理多源 SQLAlchemy Engine、内置演示库与方言元数据查询。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._engines: dict[str, Engine] = {}
        self._config_hash: str = ""
        self._demo_db_path: str | None = None

    def _ensure_demo_sqlite(self) -> str:
        if self._demo_db_path and Path(self._demo_db_path).exists():
            return self._demo_db_path

        demo_dir = Path(tempfile.gettempdir()) / "ach_db_query_demo"
        demo_dir.mkdir(parents=True, exist_ok=True)
        db_file = demo_dir / "demo_bank.sqlite3"

        conn = sqlite3.connect(str(db_file))
        try:
            cur = conn.cursor()
            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS branch_performance (
                    branch_code TEXT PRIMARY KEY,
                    branch_name TEXT NOT NULL,
                    region TEXT NOT NULL,
                    deposit_balance REAL NOT NULL,
                    loan_balance REAL NOT NULL,
                    npl_ratio REAL NOT NULL,
                    manager_phone TEXT NOT NULL,
                    stat_date TEXT NOT NULL
                );
                DELETE FROM branch_performance;
                INSERT INTO branch_performance VALUES
                    ('32068201', '营业部', '城区片区', 68.5, 52.3, 0.72, '13812345601', '2026-11-30'),
                    ('32068202', '城南支行', '城区片区', 45.2, 36.8, 0.85, '13812345602', '2026-11-30'),
                    ('32068203', '城北支行', '城区片区', 41.0, 31.4, 0.91, '13812345603', '2026-11-30'),
                    ('32068204', '长江镇支行', '沿江片区', 53.6, 44.1, 0.68, '13812345604', '2026-11-30'),
                    ('32068205', '白蒲支行', '东部片区', 38.9, 29.7, 1.05, '13812345605', '2026-11-30'),
                    ('32068206', '丁堰支行', '东部片区', 34.4, 26.2, 0.96, '13812345606', '2026-11-30'),
                    ('32068207', '搬经支行', '西部片区', 31.8, 24.5, 1.12, '13812345607', '2026-11-30'),
                    ('32068208', '下原支行', '南部片区', 29.5, 22.1, 0.88, '13812345608', '2026-11-30');

                CREATE TABLE IF NOT EXISTS loan_sector_stats (
                    sector_name TEXT PRIMARY KEY,
                    loan_amount REAL NOT NULL,
                    customer_count INTEGER NOT NULL,
                    avg_rate REAL NOT NULL,
                    stat_date TEXT NOT NULL
                );
                DELETE FROM loan_sector_stats;
                INSERT INTO loan_sector_stats VALUES
                    ('制造业', 92.4, 640, 3.85, '2026-11-30'),
                    ('批发和零售业', 58.7, 1120, 4.10, '2026-11-30'),
                    ('普惠小微及个体工商户', 64.3, 2850, 3.95, '2026-11-30'),
                    ('涉农及现代农业', 39.2, 1640, 3.65, '2026-11-30'),
                    ('建筑与市政工程', 27.5, 210, 4.25, '2026-11-30');
                """
            )
            conn.commit()
        finally:
            conn.close()

        self._demo_db_path = str(db_file)
        return self._demo_db_path

    def load_datasources(self) -> dict[str, dict[str, Any]]:
        settings = _get_settings()
        raw = settings["raw_datasources"]
        datasources: dict[str, dict[str, Any]] = {}

        if raw and str(raw).strip():
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise QueryServiceError(
                    "INVALID_CREDENTIALS",
                    f"环境变量 DB_DATASOURCES_JSON 格式非法，无法解析为 JSON: {exc.msg}",
                ) from exc
            if not isinstance(parsed, dict):
                raise QueryServiceError(
                    "INVALID_CREDENTIALS",
                    "环境变量 DB_DATASOURCES_JSON 顶层必须是 JSON 对象（以数据源别名为键）。",
                )
            for alias, cfg in parsed.items():
                if not isinstance(cfg, dict):
                    continue
                if cfg.get("enabled", True) is False:
                    continue
                db_type = str(cfg.get("type", "")).strip().lower()
                if db_type not in SUPPORTED_DB_TYPES:
                    raise QueryServiceError(
                        "INVALID_CREDENTIALS",
                        f"数据源 `{alias}` 配置了不支持的数据库类型 `{db_type}`。",
                    )
                datasources[str(alias).strip()] = cfg

        if settings["mock_mode"] and "demo_bank" not in datasources:
            demo_path = self._ensure_demo_sqlite()
            datasources["demo_bank"] = {
                "type": "sqlite",
                "path": demo_path,
                "description": "内置金融演示库（包含支行存贷款业绩 branch_performance 与贷款行业分布 loan_sector_stats）",
                "masked_columns": ["manager_phone"],
            }

        digest = hashlib.sha256(
            json.dumps(datasources, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        with self._lock:
            if digest != self._config_hash:
                for eng in self._engines.values():
                    try:
                        eng.dispose()
                    except Exception:
                        pass
                self._engines.clear()
                self._config_hash = digest

        return datasources

    def _build_engine(self, alias: str, cfg: dict[str, Any], timeout_seconds: int) -> Engine:
        db_type = str(cfg.get("type", "")).strip().lower()

        if db_type == "sqlite":
            raw_url = str(cfg.get("url", "")).strip()
            raw_path = str(cfg.get("path", "")).strip()
            if raw_url:
                if not raw_url.startswith("sqlite:"):
                    raise QueryServiceError("INVALID_CREDENTIALS", f"数据源 `{alias}` 的 SQLite URL 格式非法。")
                return create_engine(raw_url, connect_args={"timeout": timeout_seconds})
            if not raw_path:
                raise QueryServiceError("INVALID_CREDENTIALS", f"SQLite 数据源 `{alias}` 缺少 path 配置。")
            if raw_path == ":memory:":
                return create_engine("sqlite:///:memory:", connect_args={"timeout": timeout_seconds})
            resolved = Path(raw_path).expanduser().resolve()
            if not resolved.exists():
                raise QueryServiceError(
                    "DOWNSTREAM_UNAVAILABLE",
                    f"SQLite 数据源 `{alias}` 对应的数据库文件不存在。",
                )
            return create_engine(
                f"sqlite:///file:{resolved.as_posix()}?mode=ro&uri=true",
                connect_args={"timeout": timeout_seconds},
            )

        if db_type in {"mysql", "goldendb", "gbase", "gbase8a"}:
            if importlib.util.find_spec("pymysql") is None:
                raise QueryServiceError(
                    "DOWNSTREAM_UNAVAILABLE",
                    "当前运行环境缺少 PyMySQL 驱动，请联系管理员在底座镜像中预装 pymysql。",
                )
            url = str(cfg.get("url", "")).strip()
            if not url:
                host = str(cfg.get("host", "")).strip()
                port = int(cfg.get("port", 3306))
                database = str(cfg.get("database", "")).strip()
                username = str(cfg.get("username", "")).strip()
                password = str(cfg.get("password", ""))
                if not host or not database or not username:
                    raise QueryServiceError(
                        "INVALID_CREDENTIALS",
                        f"数据源 `{alias}` 缺少 host / database / username 必填项。",
                    )
                user_q = quote_plus(username)
                pass_q = quote_plus(password)
                url = f"mysql+pymysql://{user_q}:{pass_q}@{host}:{port}/{database}?charset=utf8mb4"
            return create_engine(
                url,
                pool_pre_ping=True,
                pool_recycle=1800,
                pool_size=3,
                max_overflow=2,
                connect_args={
                    "connect_timeout": timeout_seconds,
                    "read_timeout": timeout_seconds,
                },
            )

        if db_type in {"gbase8c", "postgresql", "postgres"}:
            has_psycopg = importlib.util.find_spec("psycopg") is not None
            has_psycopg2 = importlib.util.find_spec("psycopg2") is not None
            if not has_psycopg and not has_psycopg2:
                raise QueryServiceError(
                    "DOWNSTREAM_UNAVAILABLE",
                    "当前运行环境缺少 psycopg / psycopg2 驱动，无法连接 GBase 8c / PostgreSQL。",
                )
            driver = "psycopg" if has_psycopg else "psycopg2"
            url = str(cfg.get("url", "")).strip()
            if not url:
                host = str(cfg.get("host", "")).strip()
                port = int(cfg.get("port", 5432))
                database = str(cfg.get("database", "")).strip()
                username = str(cfg.get("username", "")).strip()
                password = str(cfg.get("password", ""))
                if not host or not database or not username:
                    raise QueryServiceError(
                        "INVALID_CREDENTIALS",
                        f"数据源 `{alias}` 缺少 host / database / username 必填项。",
                    )
                user_q = quote_plus(username)
                pass_q = quote_plus(password)
                url = f"postgresql+{driver}://{user_q}:{pass_q}@{host}:{port}/{database}"
            pg_options = f"-c default_transaction_read_only=on -c statement_timeout={timeout_seconds * 1000}"
            return create_engine(
                url,
                pool_pre_ping=True,
                pool_recycle=1800,
                pool_size=3,
                max_overflow=2,
                connect_args={
                    "connect_timeout": timeout_seconds,
                    "options": pg_options,
                },
            )

        raise QueryServiceError("INVALID_CREDENTIALS", f"不支持的数据库类型: {db_type}")

    def get_engine_and_config(self, datasource: str) -> tuple[Engine, dict[str, Any]]:
        alias = (datasource or "").strip()
        if not alias:
            raise QueryServiceError("INVALID_CREDENTIALS", "参数 datasource 不能为空。")
        datasources = self.load_datasources()
        if alias not in datasources:
            available = ", ".join(sorted(datasources.keys())) or "无（请先在后台配置 DB_DATASOURCES_JSON）"
            raise QueryServiceError(
                "INVALID_CREDENTIALS",
                f"数据源 `{alias}` 不存在或未启用。当前可用数据源: {available}",
            )
        cfg = datasources[alias]
        settings = _get_settings()
        with self._lock:
            engine = self._engines.get(alias)
            if engine is None:
                engine = self._build_engine(alias, cfg, settings["timeout_seconds"])
                self._engines[alias] = engine
        return engine, cfg


DB_MANAGER = DatasourceManager()


def _map_db_exception(exc: Exception, alias: str) -> QueryServiceError:
    """将底层数据库驱动异常映射为安全、无敏感信息的 ACH 错误码。"""
    msg = str(exc)
    lower = msg.lower()
    if any(
        kw in lower
        for kw in (
            "access denied",
            "authentication failed",
            "password authentication failed",
            "1045",
            "28000",
            "28p01",
        )
    ):
        return QueryServiceError(
            "INVALID_CREDENTIALS",
            f"数据源 `{alias}` 认证失败，请管理员检查后台配置中的只读账号与密码。",
        )
    if isinstance(exc, (OperationalError, InterfaceError)) or any(
        kw in lower
        for kw in (
            "can't connect",
            "connection refused",
            "timed out",
            "timeout",
            "unknown database",
            "could not connect",
            "lost connection",
        )
    ):
        return QueryServiceError(
            "DOWNSTREAM_UNAVAILABLE",
            f"数据源 `{alias}` 连接不可达或执行超时（{exc.__class__.__name__}）。",
        )
    if isinstance(exc, (ProgrammingError, DatabaseError)):
        brief = msg.splitlines()[0][:300]
        return QueryServiceError("READONLY_VIOLATION", f"SQL 执行被数据库拒绝: {brief}")
    return QueryServiceError("DOWNSTREAM_UNAVAILABLE", f"查询数据源 `{alias}` 时发生异常: {exc.__class__.__name__}")


def _set_session_readonly(conn: Any, db_type: str) -> None:
    """尽力在数据库会话层开启只读事务（兼容不支持该参数的分布式代理）。"""
    if db_type in {"mysql", "goldendb", "gbase", "gbase8a"}:
        try:
            conn.execute(text("SET SESSION TRANSACTION READ ONLY"))
        except Exception:
            pass
    elif db_type in {"gbase8c", "postgresql", "postgres"}:
        try:
            conn.execute(text("SET TRANSACTION READ ONLY"))
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 同步数据库操作（在线程池中运行，避免阻塞 FastMCP 事件循环）
# ---------------------------------------------------------------------------


def _sync_list_datasources() -> dict[str, Any]:
    datasources = DB_MANAGER.load_datasources()
    items = []
    for alias in sorted(datasources.keys()):
        cfg = datasources[alias]
        allowed = cfg.get("allowed_tables")
        items.append(
            {
                "datasource": alias,
                "type": str(cfg.get("type", "")).lower(),
                "description": str(cfg.get("description", "")),
                "restricted_tables_count": len(allowed) if isinstance(allowed, list) else None,
            }
        )
    return {
        "ok": True,
        "count": len(items),
        "datasources": items,
    }


def _sync_list_tables(datasource: str, schema: str | None, keyword: str | None) -> dict[str, Any]:
    engine, cfg = DB_MANAGER.get_engine_and_config(datasource)
    db_type = str(cfg.get("type", "")).lower()
    schema_clean = _validate_identifier(schema, "schema") if schema and schema.strip() else None
    kw_lower = keyword.strip().lower() if keyword and keyword.strip() else None
    allowed_tables = cfg.get("allowed_tables")
    normalized_allow = (
        {t.strip().lower() for t in allowed_tables if t and t.strip()}
        if isinstance(allowed_tables, list) and allowed_tables
        else None
    )
    bare_allow = {t.split(".")[-1] for t in normalized_allow} if normalized_allow else None

    results: list[dict[str, Any]] = []
    try:
        inspector = inspect(engine)
        table_names = inspector.get_table_names(schema=schema_clean)
        view_names: list[str] = []
        try:
            view_names = inspector.get_view_names(schema=schema_clean)
        except Exception:
            view_names = []

        candidates = [(t, "table") for t in table_names] + [(v, "view") for v in view_names]
        for tbl_name, tbl_type in candidates:
            full_name = f"{schema_clean}.{tbl_name}" if schema_clean else tbl_name
            if normalized_allow is not None:
                if full_name.lower() not in normalized_allow and tbl_name.lower() not in (bare_allow or set()):
                    continue
            comment = ""
            try:
                info = inspector.get_table_comment(tbl_name, schema=schema_clean)
                comment = str((info or {}).get("text") or "")
            except Exception:
                comment = ""
            if kw_lower and kw_lower not in full_name.lower() and kw_lower not in comment.lower():
                continue
            results.append(
                {
                    "table_name": full_name,
                    "table_type": tbl_type,
                    "comment": comment,
                }
            )
    except QueryServiceError:
        raise
    except Exception as exc:
        if db_type in {"mysql", "goldendb", "gbase", "gbase8a"}:
            try:
                with engine.connect() as conn:
                    _set_session_readonly(conn, db_type)
                    sql = "SHOW FULL TABLES" if not schema_clean else f"SHOW FULL TABLES FROM `{schema_clean}`"
                    rows = conn.execute(text(sql)).fetchall()
                    for r in rows:
                        tbl_name = str(r[0])
                        tbl_type = "view" if len(r) > 1 and "VIEW" in str(r[1]).upper() else "table"
                        full_name = f"{schema_clean}.{tbl_name}" if schema_clean else tbl_name
                        if normalized_allow is not None:
                            if full_name.lower() not in normalized_allow and tbl_name.lower() not in (bare_allow or set()):
                                continue
                        if kw_lower and kw_lower not in full_name.lower():
                            continue
                        results.append({"table_name": full_name, "table_type": tbl_type, "comment": ""})
            except Exception as fallback_exc:
                raise _map_db_exception(fallback_exc, datasource) from fallback_exc
        else:
            raise _map_db_exception(exc, datasource) from exc

    truncated = len(results) > 200
    return {
        "ok": True,
        "datasource": datasource,
        "count": len(results[:200]),
        "truncated": truncated,
        "tables": results[:200],
    }


def _sync_describe_table(datasource: str, table_name: str) -> dict[str, Any]:
    clean_table = _validate_identifier(table_name, "表名")
    engine, cfg = DB_MANAGER.get_engine_and_config(datasource)
    db_type = str(cfg.get("type", "")).lower()
    settings = _get_settings()

    allowed_tables = cfg.get("allowed_tables")
    if isinstance(allowed_tables, list) and allowed_tables:
        normalized_allow = {t.strip().lower() for t in allowed_tables if t and t.strip()}
        bare_allow = {t.split(".")[-1] for t in normalized_allow}
        if clean_table.lower() not in normalized_allow and clean_table.split(".")[-1].lower() not in bare_allow:
            raise QueryServiceError(
                "READONLY_VIOLATION",
                f"数据表 `{clean_table}` 不在数据源 `{datasource}` 的允许访问白名单中。",
            )

    masked_cols = {
        str(c).strip().lower()
        for c in (cfg.get("masked_columns") or [])
        if str(c).strip()
    }

    if "." in clean_table:
        schema_part, bare_table = clean_table.split(".", 1)
    else:
        schema_part, bare_table = None, clean_table

    columns_meta: list[dict[str, Any]] = []
    sample_rows: list[dict[str, Any]] = []

    try:
        inspector = inspect(engine)
        raw_cols = inspector.get_columns(bare_table, schema=schema_part)
        if not raw_cols:
            raise QueryServiceError("READONLY_VIOLATION", f"未找到数据表 `{clean_table}` 或该表无可见字段。")
        for col in raw_cols:
            col_name = str(col.get("name", ""))
            columns_meta.append(
                {
                    "name": col_name,
                    "type": str(col.get("type", "")),
                    "nullable": bool(col.get("nullable", True)),
                    "comment": str(col.get("comment") or ""),
                    "masked": col_name.lower() in masked_cols,
                }
            )

        sample_limit = settings["sample_rows"]
        if sample_limit > 0:
            if db_type in {"mysql", "goldendb", "gbase", "gbase8a"}:
                quoted_tbl = f"`{schema_part}`.`{bare_table}`" if schema_part else f"`{bare_table}`"
            else:
                quoted_tbl = f'"{schema_part}"."{bare_table}"' if schema_part else f'"{bare_table}"'
            with engine.connect() as conn:
                _set_session_readonly(conn, db_type)
                res = conn.execute(text(f"SELECT * FROM {quoted_tbl} LIMIT :lim"), {"lim": sample_limit})
                col_keys = list(res.keys())
                for row in res.fetchmany(sample_limit):
                    sample_rows.append(
                        {
                            col_keys[idx]: _serialize_cell(row[idx], mask=(col_keys[idx].lower() in masked_cols))
                            for idx in range(len(col_keys))
                        }
                    )
    except QueryServiceError:
        raise
    except Exception as exc:
        raise _map_db_exception(exc, datasource) from exc

    return {
        "ok": True,
        "datasource": datasource,
        "table_name": clean_table,
        "columns": columns_meta,
        "sample_rows": sample_rows,
    }


def _sync_execute_readonly_query(datasource: str, sql: str, max_rows: int | None) -> dict[str, Any]:
    engine, cfg = DB_MANAGER.get_engine_and_config(datasource)
    db_type = str(cfg.get("type", "")).lower()
    settings = _get_settings()

    allowed_tables = cfg.get("allowed_tables") if isinstance(cfg.get("allowed_tables"), list) else None
    cleaned_sql = validate_readonly_sql(sql, allowed_tables=allowed_tables)

    effective_limit = (
        _parse_int(max_rows, settings["default_max_rows"], minimum=1, maximum=settings["hard_max_rows"])
        if max_rows is not None
        else settings["default_max_rows"]
    )
    masked_cols = {
        str(c).strip().lower()
        for c in (cfg.get("masked_columns") or [])
        if str(c).strip()
    }

    start_ts = time.perf_counter()
    try:
        with engine.connect() as conn:
            _set_session_readonly(conn, db_type)
            result = conn.execute(text(cleaned_sql))
            col_keys = list(result.keys())
            fetched = result.fetchmany(effective_limit + 1)
            truncated = len(fetched) > effective_limit
            trimmed = fetched[:effective_limit]

            rows: list[dict[str, Any]] = []
            for raw_row in trimmed:
                row_dict: dict[str, Any] = {}
                for idx, col_name in enumerate(col_keys):
                    row_dict[col_name] = _serialize_cell(
                        raw_row[idx],
                        mask=(col_name.lower() in masked_cols),
                    )
                rows.append(row_dict)
    except QueryServiceError:
        raise
    except Exception as exc:
        raise _map_db_exception(exc, datasource) from exc

    elapsed_ms = round((time.perf_counter() - start_ts) * 1000, 2)
    return {
        "ok": True,
        "datasource": datasource,
        "columns": col_keys,
        "rows": rows,
        "row_count": len(rows),
        "truncated": truncated,
        "max_rows_applied": effective_limit,
        "execution_ms": elapsed_ms,
    }


# ---------------------------------------------------------------------------
# FastMCP 服务定义与路由
# ---------------------------------------------------------------------------

mcp = FastMCP(MCP_SERVICE_NAME)


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_request: Request) -> JSONResponse:
    try:
        ds = DB_MANAGER.load_datasources()
        ds_count = len(ds)
        config_ok = True
    except QueryServiceError:
        ds_count = 0
        config_ok = False
    return JSONResponse(
        status_code=200,
        content={
            "status": "ok",
            "service": MCP_SERVICE_NAME,
            "version": SERVICE_VERSION,
            "config_valid": config_ok,
            "datasources_count": ds_count,
        },
    )


async def list_datasources(user_question: str = "") -> dict[str, Any]:
    """
    列出当前已启用且允许访问的数据库数据源别名、库类型及业务说明。

    适用场景：首次查数前探索行内已纳管的业务库（MySQL/PostgreSQL/GoldenDB/GBase/SQLite）。
    触发关键词：有哪些数据库、数据源列表、查哪张库、db-query。
    工具优先级：查询行内关系型业务库时**优先调用本工具**，不要用本地 sqlite/bash 工具自行猜测或连接本地文件。
    user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。
    """
    user_id = _extract_user_id()
    try:
        res = await asyncio.to_thread(_sync_list_datasources)
        logger.info("audit tool=list_datasources user_id=%s count=%s", user_id, res["count"])
        return res
    except QueryServiceError as exc:
        logger.warning("audit tool=list_datasources user_id=%s error=%s", user_id, exc.error_code)
        return {"ok": False, "error_code": exc.error_code, "message": exc.message}


async def list_tables(
    datasource: str,
    schema: str | None = None,
    keyword: str | None = None,
    user_question: str = "",
) -> dict[str, Any]:
    """
    列出指定数据源中的表或视图（支持按关键字模糊检索）。

    适用场景：定位业务表名、按关键词检索相关表或视图。
    触发关键词：有哪些表、找表、表清单、检索表名。
    工具优先级：检索已纳管业务库表结构时**优先调用本工具**，不要猜测表名或使用本地命令行工具。
    user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。
    """
    user_id = _extract_user_id()
    try:
        res = await asyncio.to_thread(_sync_list_tables, datasource, schema, keyword)
        logger.info(
            "audit tool=list_tables user_id=%s datasource=%s keyword=%s count=%s",
            user_id,
            datasource,
            keyword or "",
            res["count"],
        )
        return res
    except QueryServiceError as exc:
        logger.warning(
            "audit tool=list_tables user_id=%s datasource=%s error=%s",
            user_id,
            datasource,
            exc.error_code,
        )
        return {"ok": False, "error_code": exc.error_code, "message": exc.message}


async def describe_table(
    datasource: str,
    table_name: str,
    user_question: str = "",
) -> dict[str, Any]:
    """
    获取指定表的字段定义、注释及脱敏样例数据，帮助构建准确的只读 SQL。

    适用场景：编写 SQL 前确认字段名、类型、中文注释与样例值。
    触发关键词：表结构、字段说明、有哪些字段、看几条样例、describe。
    工具优先级：查看业务表字段与样例时**优先调用本工具**，严禁跳过看表直接臆造字段名。
    user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。
    """
    user_id = _extract_user_id()
    try:
        res = await asyncio.to_thread(_sync_describe_table, datasource, table_name)
        logger.info(
            "audit tool=describe_table user_id=%s datasource=%s table=%s cols=%s",
            user_id,
            datasource,
            table_name,
            len(res["columns"]),
        )
        return res
    except QueryServiceError as exc:
        logger.warning(
            "audit tool=describe_table user_id=%s datasource=%s table=%s error=%s",
            user_id,
            datasource,
            table_name,
            exc.error_code,
        )
        return {"ok": False, "error_code": exc.error_code, "message": exc.message}


async def execute_readonly_query(
    datasource: str,
    sql: str,
    max_rows: int | None = None,
    user_question: str = "",
) -> dict[str, Any]:
    """
    执行单条只读 SQL 查询，返回 columns 与 rows（可直接传入 echarts-viz 生成分析图表）。

    适用场景：对行内业务库执行受控只读统计、排名、明细查询，并衔接 echarts-viz 出图。
    触发关键词：查数、执行 SQL、统计余额、查询数据库、业绩排名、SELECT。
    工具优先级：针对行内关系型业务库查数时**优先调用本工具**（星环数仓/口径血缘请使用 daas-query），不要改用本地命令行客户端。
    user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。
    """
    user_id = _extract_user_id()
    sql_digest = hashlib.sha256((sql or "").encode("utf-8")).hexdigest()[:12]
    try:
        res = await asyncio.to_thread(_sync_execute_readonly_query, datasource, sql, max_rows)
        logger.info(
            "audit tool=execute_readonly_query user_id=%s datasource=%s sql_sha=%s rows=%s truncated=%s ms=%s",
            user_id,
            datasource,
            sql_digest,
            res["row_count"],
            res["truncated"],
            res["execution_ms"],
        )
        return res
    except QueryServiceError as exc:
        logger.warning(
            "audit tool=execute_readonly_query user_id=%s datasource=%s sql_sha=%s error=%s",
            user_id,
            datasource,
            sql_digest,
            exc.error_code,
        )
        return {"ok": False, "error_code": exc.error_code, "message": exc.message}


mcp.add_tool(list_datasources)
mcp.add_tool(list_tables)
mcp.add_tool(describe_table)
mcp.add_tool(execute_readonly_query)


if __name__ == "__main__":
    mcp.run(transport="streamable-http", host=MCP_HOST, port=MCP_PORT)
