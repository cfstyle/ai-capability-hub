# -*- coding: utf-8 -*-
"""daas-biz MCP 服务极薄入口（一核多壳：复用 ../daas-query/engine.py）。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

_BIZ_DIR = Path(__file__).resolve().parent
os.environ.setdefault("MCP_SERVICE_NAME", "daas-biz")
os.environ.setdefault("MCP_SERVICE_VERSION", "1.0.1")
os.environ.setdefault("DAAS_AUDIENCE_MODE", "business")
os.environ.setdefault("DAAS_BUSINESS_ACL_PATH", str(_BIZ_DIR / "rules" / "business_acl.json"))
os.environ.setdefault("DAAS_ROW_POLICY_PATH", str(_BIZ_DIR / "rules" / "row_policy.json"))

for _p in (str(_BIZ_DIR), str(_BIZ_DIR.parent / "daas-query")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from biz_guard import BizGuard  # noqa: E402
from engine import register_biz_guard, run_server  # noqa: E402

register_biz_guard(BizGuard())

if __name__ == "__main__":
    run_server()
