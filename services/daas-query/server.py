# -*- coding: utf-8 -*-
"""
daas-query MCP 服务极薄入口（委托给共享引擎 engine.py）。
"""

from __future__ import annotations

import sys
from pathlib import Path

_SERVICE_DIR = str(Path(__file__).resolve().parent)
if _SERVICE_DIR not in sys.path:
    sys.path.insert(0, _SERVICE_DIR)

from engine import (  # noqa: E402, F401
    MCP_HOST,
    MCP_PORT,
    MCP_SERVICE_NAME,
    SERVICE_VERSION,
    STANDARD_ERROR_CODES,
    _CUSTOM_HTTP_TRANSPORT,
    _call_sp_manager,
    _error_payload,
    _extract_user_id,
    _get_settings,
    _normalize_http_error,
    _parse_bool,
    _parse_int,
    describe_table,
    diagnose_sp_changes,
    execute_readonly_query,
    get_sp_detail,
    healthz,
    list_datasources,
    list_tables,
    mcp,
    run_server,
    search_golden_sql,
    search_sp_catalog,
    trace_sp_lineage,
)

if __name__ == "__main__":
    run_server()
