# -*- coding: utf-8 -*-
import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest

SERVICE_DIR = Path(__file__).resolve().parents[1]
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

import server  # noqa: E402


class _DummyRequest:
    def __init__(self, headers: dict[str, str]) -> None:
        self.headers = headers


class _DummyReqCtx:
    def __init__(self, headers: dict[str, str]) -> None:
        self.request = _DummyRequest(headers)


class _DummyContext:
    def __init__(self, headers: dict[str, str]) -> None:
        self.request_context = _DummyReqCtx(headers)


def test_healthz_and_mock_mode_all_8_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOCK_MODE", "true")
    monkeypatch.setenv("SP_MANAGER_BASE_URL", "http://sp-manager.local:8000")
    monkeypatch.setenv("SP_MANAGER_API_KEY", "")

    resp = asyncio.run(server.healthz(None))  # type: ignore[arg-type]
    assert resp.status_code == 200
    body = json.loads(resp.body.decode("utf-8"))
    assert body["status"] == "ok"
    assert body["version"] == "2.3.1"
    assert body["mode"] == "mock"

    r0 = asyncio.run(server.search_golden_sql("存贷款余额", datasource="demo_daas", limit=5))
    assert r0["ok"] is True and r0["count"] >= 1
    first_gold = r0["items"][0]
    for field in ("title", "sql_template", "tables_used", "caliber_notes", "source_type", "table_layer"):
        assert field in first_gold

    r1 = asyncio.run(server.search_sp_catalog("存贷款"))
    assert r1["ok"] is True and r1["count"] >= 1

    r2 = asyncio.run(server.trace_sp_lineage("dw_mart.rpt_branch_deposit_loan", direction="upstream", depth=2))
    assert r2["ok"] is True and len(r2["edges"]) >= 1

    r3 = asyncio.run(server.get_sp_detail("P_RPT_BRANCH_DEPOSIT_LOAN", database_name="dw_mart"))
    assert r3["ok"] is True and "source_code" in r3

    r4 = asyncio.run(server.diagnose_sp_changes("dw_mart.rpt_branch_deposit_loan", days=15))
    assert r4["ok"] is True and len(r4["changes"]) >= 1

    r5 = asyncio.run(server.list_datasources())
    assert r5["ok"] is True and r5["datasources"][0]["datasource"] == "demo_daas"

    r6 = asyncio.run(server.list_tables("demo_daas", keyword="branch"))
    assert r6["ok"] is True and r6["count"] == 1

    r7 = asyncio.run(server.describe_table("demo_daas", "dw_mart.rpt_branch_deposit_loan"))
    assert r7["ok"] is True and r7["sample_rows"][0]["cust_mgr_id"] == "3206********1234"

    r8 = asyncio.run(
        server.execute_readonly_query(
            "demo_daas",
            "SELECT org_name, dep_bal_yi FROM dw_mart.rpt_branch_deposit_loan",
            max_rows=3,
        )
    )
    assert r8["ok"] is True and r8["row_count"] == 3 and r8["truncated"] is True


def test_proxy_headers_routing_and_error_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOCK_MODE", "false")
    monkeypatch.setenv("SP_MANAGER_BASE_URL", "http://sp-manager.internal:8000")
    monkeypatch.setenv("SP_MANAGER_API_PREFIX", "/api/mcp")
    monkeypatch.setenv("SP_MANAGER_API_KEY", "secret-bridge-key")

    captured: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            {
                "method": request.method,
                "url": str(request.url),
                "api_key": request.headers.get("X-Internal-Api-Key"),
                "user_id": request.headers.get("X-Hub-User-Id"),
                "auth": request.headers.get("Authorization"),
                "body": request.content.decode("utf-8") if request.content else "",
            }
        )
        if request.url.path == "/api/mcp/sp/search/":
            return httpx.Response(200, json={"ok": True, "count": 1, "items": [{"procedure_name": "P_TEST"}]})
        if request.url.path == "/api/mcp/daas/query/":
            payload = json.loads(request.content.decode("utf-8"))
            if "DELETE" in payload["sql"].upper():
                return httpx.Response(
                    400,
                    json={"ok": False, "error_code": "READONLY_VIOLATION", "message": "禁止写语句"},
                )
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "datasource": payload["datasource"],
                    "columns": ["org_name"],
                    "rows": [{"org_name": "营业部"}],
                    "row_count": 1,
                    "truncated": False,
                },
            )
        if request.url.path == "/api/mcp/sp/detail/":
            return httpx.Response(404, json={"ok": False, "error_code": "NOT_FOUND", "message": "存储过程不存在"})
        return httpx.Response(401, json={"ok": False, "error_code": "INVALID_CREDENTIALS", "message": "密钥错误"})

    monkeypatch.setattr(server, "_CUSTOM_HTTP_TRANSPORT", httpx.MockTransport(handler))
    ctx = _DummyContext({"X-Hub-User-Id": "emp_0089", "Authorization": "Bearer SHOULD_NOT_FORWARD"})

    # 1. GET /api/mcp/sp/search/
    res_search = asyncio.run(server.search_sp_catalog("两增", database_name="dw_mart", limit=10, ctx=ctx))  # type: ignore[arg-type]
    assert res_search["ok"] is True
    assert captured[-1]["method"] == "GET"
    assert captured[-1]["api_key"] == "secret-bridge-key"
    assert captured[-1]["user_id"] == "emp_0089"
    assert captured[-1]["auth"] is None
    assert "keyword=%E4%B8%A4%E5%A2%9E" in str(captured[-1]["url"])

    # 2. POST /api/mcp/daas/query/ 正常查询
    res_q = asyncio.run(
        server.execute_readonly_query("daas_prod", "SELECT org_name FROM dw_mart.rpt_test", max_rows=50, columns_format="lower", ctx=ctx)  # type: ignore[arg-type]
    )
    assert res_q["ok"] is True and res_q["rows"][0]["org_name"] == "营业部"
    sent_body = json.loads(str(captured[-1]["body"]))
    assert sent_body == {
        "datasource": "daas_prod",
        "sql": "SELECT org_name FROM dw_mart.rpt_test",
        "max_rows": 50,
        "columns_format": "lower",
    }

    # 3. 透传 READONLY_VIOLATION
    res_deny = asyncio.run(server.execute_readonly_query("daas_prod", "DELETE FROM t", ctx=ctx))  # type: ignore[arg-type]
    assert res_deny["ok"] is False and res_deny["error_code"] == "READONLY_VIOLATION"

    # 4. 透传 NOT_FOUND
    res_404 = asyncio.run(server.get_sp_detail("P_MISSING", ctx=ctx))  # type: ignore[arg-type]
    assert res_404["ok"] is False and res_404["error_code"] == "NOT_FOUND"

    # 5. 透传 401 -> INVALID_CREDENTIALS
    res_401 = asyncio.run(server.list_datasources(ctx=ctx))  # type: ignore[arg-type]
    assert res_401["ok"] is False and res_401["error_code"] == "INVALID_CREDENTIALS"


def test_missing_api_key_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOCK_MODE", "false")
    monkeypatch.setenv("SP_MANAGER_API_KEY", "")
    res = asyncio.run(server.list_datasources())
    assert res["ok"] is False and res["error_code"] == "INVALID_CREDENTIALS"


def test_search_golden_sql_forwarding_clamping_and_graceful_degradation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MOCK_MODE", "false")
    monkeypatch.setenv("SP_MANAGER_BASE_URL", "http://sp-manager.internal:8000")
    monkeypatch.setenv("SP_MANAGER_API_PREFIX", "/api/mcp")
    monkeypatch.setenv("SP_MANAGER_API_KEY", "secret-bridge-key")
    monkeypatch.setenv("DAAS_AUDIENCE_MODE", "executive")

    captured_requests: list[httpx.Request] = []

    def handler_ok(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        return httpx.Response(
            200,
            json={
                "ok": True,
                "count": 1,
                "items": [
                    {
                        "title": "支行存贷款日报",
                        "sql_template": "SELECT org_name, dep_bal_yi FROM dw_mart.rpt_branch_deposit_loan",
                        "tables_used": ["dw_mart.rpt_branch_deposit_loan"],
                        "caliber_notes": "剔除同业往来",
                        "source_type": "ask_data_archive",
                        "table_layer": "rpt",
                    }
                ],
            },
        )

    monkeypatch.setattr(server, "_CUSTOM_HTTP_TRANSPORT", httpx.MockTransport(handler_ok))
    ctx = _DummyContext({"X-Hub-User-Id": "emp_0099"})

    res = asyncio.run(
        server.search_golden_sql("支行存款", datasource="daas_prod", limit=50, ctx=ctx)  # type: ignore[arg-type]
    )
    assert res["ok"] is True
    assert res["count"] == 1
    assert "_presentation_rule" in res
    assert len(captured_requests) == 1
    req = captured_requests[0]
    assert req.method == "GET"
    assert req.url.path == "/api/mcp/golden-sqls/search/"
    assert req.url.params["q"] == "支行存款"
    assert req.url.params["datasource"] == "daas_prod"
    assert req.url.params["audience_mode"] == "executive"
    assert req.url.params["limit"] == "10"

    # 1. sp-manager 尚未升级返回 404 时优雅降级
    def handler_404(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "Not Found"})

    monkeypatch.setattr(server, "_CUSTOM_HTTP_TRANSPORT", httpx.MockTransport(handler_404))
    res_404 = asyncio.run(server.search_golden_sql("支行存款", ctx=ctx))  # type: ignore[arg-type]
    assert res_404["ok"] is True
    assert res_404["degraded"] is True
    assert res_404["count"] == 0
    assert res_404["items"] == []
    assert "降级" in res_404["message"]

    # 2. 下游连接不可用时同样优雅降级，不阻断查数链路
    def handler_down(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(server, "_CUSTOM_HTTP_TRANSPORT", httpx.MockTransport(handler_down))
    res_down = asyncio.run(server.search_golden_sql("支行存款", ctx=ctx))  # type: ignore[arg-type]
    assert res_down["ok"] is True
    assert res_down["degraded"] is True
    assert res_down["items"] == []


def test_search_golden_sql_datasource_whitelist_and_tables_used_annotation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MOCK_MODE", "false")
    monkeypatch.setenv("SP_MANAGER_BASE_URL", "http://sp-manager.internal:8000")
    monkeypatch.setenv("SP_MANAGER_API_KEY", "secret-key")
    monkeypatch.setenv("DAAS_AUDIENCE_MODE", "executive")
    monkeypatch.setenv("DAAS_ALLOWED_DATASOURCES", "daas_prod")

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "ok": True,
                "count": 3,
                "items": [
                    {
                        "title": "白名单汇总模板",
                        "datasource": "daas_prod",
                        "tables_used": ["dw_mart.rpt_branch_deposit_loan"],
                    },
                    {
                        "title": "非白名单数据源模板",
                        "datasource": "secret_hr_db",
                        "tables_used": ["hr.hr_salary"],
                    },
                    {
                        "title": "含受限明细表的模板",
                        "datasource": "",
                        "tables_used": ["ods.ods_cust_detail"],
                    },
                ],
            },
        )

    monkeypatch.setattr(server, "_CUSTOM_HTTP_TRANSPORT", httpx.MockTransport(handler))
    res = asyncio.run(server.search_golden_sql("存款"))
    assert res["ok"] is True
    # 过滤掉非白名单 datasource=secret_hr_db 的条目，保留 daas_prod 与空 datasource 条目
    assert res["count"] == 2
    titles = [item["title"] for item in res["items"]]
    assert titles == ["白名单汇总模板", "含受限明细表的模板"]
    # 校验 tables_used 被 annotate_restricted_tables 扫描并提前打标
    assert "ods.ods_cust_detail" in res.get("restricted_tables", [])
    assert "policy_hint" in res
