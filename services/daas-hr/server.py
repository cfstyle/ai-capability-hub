# -*- coding: utf-8 -*-
"""
daas-hr MCP 服务极薄入口（一核多壳：复用 ../daas-query/engine.py）。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("MCP_SERVICE_NAME", "daas-hr")
os.environ.setdefault("MCP_SERVICE_VERSION", "1.0.1")
os.environ.setdefault("DAAS_AUDIENCE_MODE", "hr")

_CORE_DIR = str(Path(__file__).resolve().parent.parent / "daas-query")
if _CORE_DIR not in sys.path:
    sys.path.insert(0, _CORE_DIR)

from engine import run_server  # noqa: E402

if __name__ == "__main__":
    run_server()
