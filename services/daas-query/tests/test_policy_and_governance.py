# -*- coding: utf-8 -*-
import asyncio
import json
import logging
import sys
from pathlib import Path
from urllib.parse import unquote

import httpx
import pytest

SERVICE_DIR = Path(__file__).resolve().parents[1]
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

import engine  # noqa: E402
import policy  # noqa: E402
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


def test_desensitize_rows_dual_mode_and_extra_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DAAS_AUDIENCE_MODE", "tech")
    monkeypatch.setenv("DAAS_MASK_EXTRA_COLUMNS", "home_addr,tax_code")
    p = policy.load_policy()
    assert p.mask_enabled is True

    rows = [
        {
            "cust_name": "张三丰",
            "salary": 25000.0,
            "hotel_cnt": 12,
            "home_addr": "江苏省南通市崇川区青年路1号",
            "remark": "身份证32068219900101123X，手机13812345678，卡号6222021001123456789",
        }
    ]
    masked, cols = policy.desensitize_rows(rows, p)
    assert masked[0]["cust_name"] == "张**"
    assert masked[0]["salary"] == "***"
    assert masked[0]["hotel_cnt"] == 12  # tel 关键词不能误伤 hotel_cnt
    assert "青年路1号" not in masked[0]["home_addr"]
    assert "320682********123X" in masked[0]["remark"]
    assert "138****5678" in masked[0]["remark"]
    assert "622202*********6789" in masked[0]["remark"]
    assert set(cols) == {"cust_name", "salary", "home_addr", "remark"}

    # 关闭脱敏时原样返回
    monkeypatch.setenv("DAAS_MASK_ENABLED", "false")
    p_off = policy.load_policy()
    unmasked, cols_off = policy.desensitize_rows(rows, p_off)
    assert unmasked[0]["cust_name"] == "张三丰"
    assert cols_off == []


def test_deny_patterns_union_and_extract_sql_tables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DAAS_AUDIENCE_MODE", "executive")
    monkeypatch.setenv("DAAS_DENY_TABLE_PATTERNS", "^tmp_,_bak$")
    p = policy.load_policy()

    # 预设黑名单必须保留并与环境变量做并集
    assert "^ods_" in p.deny_table_patterns
    assert "^tmp_" in p.deny_table_patterns
    assert "_bak$" in p.deny_table_patterns
    assert not policy.is_table_allowed("ods.core_acct_bal_d", p)
    assert not policy.is_table_allowed("dw_mart.dwd_loan_detail", p)
    assert not policy.is_table_allowed("dw_mart.tmp_stage_01", p)
    assert not policy.is_table_allowed("dw_mart.rpt_user_bak", p)
    assert policy.is_table_allowed("dw_mart.rpt_branch_deposit_loan", p)

    sql = """
    -- FROM ods.comment_fake
    SELECT
        'FROM ods.single_quote_fake' AS s1,
        "JOIN dwd.double_quote_fake" AS s2,
        /* JOIN hr.block_comment_fake */
        a.org_name
    FROM `ods`.`core_acct_bal_d` a
    LEFT JOIN "dw_mart"."rpt_branch_deposit_loan" b ON a.org_id = b.org_id
    JOIN tmp_stage_01 c ON a.id = c.id
    """
    tables = policy.extract_sql_tables(sql)
    assert tables == ["ods.core_acct_bal_d", "dw_mart.rpt_branch_deposit_loan", "tmp_stage_01"]


def test_policy_refusal_and_three_layer_interception(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOCK_MODE", "false")
    monkeypatch.setenv("SP_MANAGER_BASE_URL", "http://sp-manager.internal:8000")
    monkeypatch.setenv("SP_MANAGER_API_KEY", "secret-key")
    monkeypatch.setenv("DAAS_AUDIENCE_MODE", "executive")
    monkeypatch.setenv("DAAS_ALLOWED_DATASOURCES", "daas_prod")

    called_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        called_paths.append(request.url.path)
        if request.url.path == "/api/mcp/daas/datasources/":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "count": 2,
                    "datasources": [
                        {"datasource": "daas_prod", "description": "生产数仓"},
                        {"datasource": "hr_secret", "description": "人事库"},
                    ],
                },
            )
        if request.url.path == "/api/mcp/daas/tables/":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "datasource": "daas_prod",
                    "count": 3,
                    "tables": [
                        {"table_name": "dw_mart.rpt_branch_deposit_loan"},
                        {"table_name": "ods.core_acct_bal_d"},
                        {"table_name": "hr.emp_salary"},
                    ],
                },
            )
        raise AssertionError(f"受限请求不应转发至 sp-manager: {request.url.path}")

    monkeypatch.setattr(server, "_CUSTOM_HTTP_TRANSPORT", httpx.MockTransport(handler))

    # 1. list_datasources 过滤
    ds_res = asyncio.run(server.list_datasources())
    assert ds_res["ok"] is True
    assert ds_res["count"] == 1
    assert [d["datasource"] for d in ds_res["datasources"]] == ["daas_prod"]

    # 2. list_tables 过滤 + 未授权数据源拦截
    tbl_res = asyncio.run(server.list_tables("daas_prod"))
    assert tbl_res["ok"] is True
    assert tbl_res["count"] == 1
    assert tbl_res["tables"][0]["table_name"] == "dw_mart.rpt_branch_deposit_loan"

    ds_deny = asyncio.run(server.list_tables("hr_secret"))
    assert ds_deny["ok"] is False
    assert ds_deny["policy_blocked"] is True
    assert ds_deny["retryable"] is False

    # 3. describe_table 拦截明细表（不发 HTTP）
    before_calls = len(called_paths)
    desc_deny = asyncio.run(server.describe_table("daas_prod", "ods.core_acct_bal_d"))
    assert len(called_paths) == before_calls
    assert desc_deny["ok"] is False
    assert desc_deny["error_code"] == "READONLY_VIOLATION"
    assert desc_deny["policy_blocked"] is True
    assert desc_deny["retryable"] is False
    assert desc_deny["blocked_tables"] == ["ods.core_acct_bal_d"]
    assert "请勿重试" in desc_deny["message"]

    # 4. execute_readonly_query SQL 静态拦截（不发 HTTP）
    q_deny = asyncio.run(
        server.execute_readonly_query("daas_prod", "SELECT * FROM dw_mart.rpt_a JOIN ods.core_acct_bal_d ON 1=1")
    )
    assert len(called_paths) == before_calls
    assert q_deny["ok"] is False
    assert q_deny["error_code"] == "READONLY_VIOLATION"
    assert q_deny["policy_blocked"] is True
    assert q_deny["retryable"] is False
    assert q_deny["blocked_tables"] == ["ods.core_acct_bal_d"]


def test_lineage_annotation_and_presentation_modes_preserve_source(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOCK_MODE", "true")

    # tech 模式：不注入 _presentation_rule，不打受限表标（deny_table_patterns=[]）
    monkeypatch.setenv("DAAS_AUDIENCE_MODE", "tech")
    r_lineage_tech = asyncio.run(server.trace_sp_lineage("dw_mart.rpt_branch_deposit_loan"))
    assert "_presentation_rule" not in r_lineage_tech
    assert "restricted_tables" not in r_lineage_tech

    # executive 模式：保留完整源码与血缘节点，同时标注 restricted_tables 并注入 _presentation_rule
    monkeypatch.setenv("DAAS_AUDIENCE_MODE", "executive")
    r_lineage_exec = asyncio.run(server.trace_sp_lineage("dw_mart.rpt_branch_deposit_loan"))
    assert len(r_lineage_exec["nodes"]) == 3
    assert "ods.core_acct_bal_d" in r_lineage_exec["restricted_tables"]
    assert "禁止直接发起 SQL 查询" in r_lineage_exec["policy_hint"]
    assert "T-1 日终跑批" in r_lineage_exec["_presentation_rule"]

    r_detail_exec = asyncio.run(server.get_sp_detail("P_RPT_BRANCH_DEPOSIT_LOAN"))
    assert "CREATE OR REPLACE PROCEDURE" in r_detail_exec["source_code"]
    assert "ods.core_acct_bal_d" in r_detail_exec["restricted_tables"]
    assert "高管业务简报规范" in r_detail_exec["_presentation_rule"]

    # branch 模式：切换为支行经营看板规范
    monkeypatch.setenv("DAAS_AUDIENCE_MODE", "branch")
    r_detail_branch = asyncio.run(server.get_sp_detail("P_RPT_BRANCH_DEPOSIT_LOAN"))
    assert "支行经营看板规范" in r_detail_branch["_presentation_rule"]
    assert "T-1 日终跑批" in r_detail_branch["_presentation_rule"]


def test_max_rows_cap_key_order_header_passthrough_and_archive_log(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("MOCK_MODE", "false")
    monkeypatch.setenv("SP_MANAGER_BASE_URL", "http://sp-manager.internal:8000")
    monkeypatch.setenv("SP_MANAGER_API_KEY", "secret-key")
    monkeypatch.setenv("DAAS_AUDIENCE_MODE", "branch")  # max_rows_cap = 50
    monkeypatch.setenv("DAAS_MASK_ENABLED", "true")

    captured: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            {
                "headers": dict(request.headers),
                "body": json.loads(request.content.decode("utf-8")),
            }
        )
        return httpx.Response(
            200,
            json={
                "ok": True,
                "datasource": "daas_prod",
                "columns": ["org_name", "mobile", "dep_bal_yi"],
                "rows": [
                    {"org_name": "营业部", "mobile": "13812345678", "dep_bal_yi": 68.5},
                ],
                "row_count": 1,
                "truncated": False,
                "max_rows_applied": 50,
                "execution_ms": 12.3,
            },
        )

    monkeypatch.setattr(engine, "_CUSTOM_HTTP_TRANSPORT", httpx.MockTransport(handler))
    ctx = _DummyContext({"X-Hub-User-Id": "u_branch_01"})

    with caplog.at_level(logging.INFO, logger=engine.MCP_SERVICE_NAME):
        res = asyncio.run(
            server.execute_readonly_query(
                datasource="daas_prod",
                sql="SELECT org_name, mobile, dep_bal_yi FROM dw_mart.rpt_branch_deposit_loan LIMIT 3",
                max_rows=500,
                user_question="帮我看看营业部最近存款情况",
                query_stage="explore",
                ctx=ctx,  # type: ignore[arg-type]
            )
        )

    assert res["ok"] is True
    # 1. max_rows 强制封顶为 branch 模式 50
    assert captured[-1]["body"]["max_rows"] == 50  # type: ignore[index]
    # 2. body 不含新参数，header 透传 query_stage 与 URL 编码后的 user_question
    assert "user_question" not in captured[-1]["body"]  # type: ignore[operator]
    assert "query_stage" not in captured[-1]["body"]  # type: ignore[operator]
    headers = captured[-1]["headers"]  # type: ignore[assignment]
    assert headers["x-daas-query-stage"] == "explore"
    assert unquote(headers["x-daas-user-question"]) == "帮我看看营业部最近存款情况"

    # 3. 脱敏生效
    assert res["mask_applied"] is True
    assert res["masked_columns"] == ["mobile"]
    assert res["rows"][0]["mobile"] == "138****5678"
    assert res["tables_hit"] == ["dw_mart.rpt_branch_deposit_loan"]
    assert res["query_stage"] == "explore"

    # 4. 关键概要字段排在 rows 之前
    keys = list(res.keys())
    rows_idx = keys.index("rows")
    for summary_key in (
        "ok",
        "row_count",
        "truncated",
        "columns",
        "mask_applied",
        "masked_columns",
        "tables_hit",
        "query_stage",
    ):
        assert keys.index(summary_key) < rows_idx

    # 5. [QUERY_ARCHIVE] 结构化日志验证
    archive_lines = [rec.message for rec in caplog.records if "[QUERY_ARCHIVE]" in rec.message]
    assert len(archive_lines) == 1
    archive_payload = json.loads(archive_lines[0].split("[QUERY_ARCHIVE]", 1)[1].strip())
    assert archive_payload["user_id"] == "u_branch_01"
    assert archive_payload["user_question"] == "帮我看看营业部最近存款情况"
    assert archive_payload["query_stage"] == "explore"
    assert archive_payload["is_explore_heuristic"] is True
    assert archive_payload["tables_hit"] == ["dw_mart.rpt_branch_deposit_loan"]
    assert archive_payload["row_count"] == 1
    assert archive_payload["status"] == "ok"
    assert archive_payload["mask_applied"] is True
    assert len(archive_payload["sql_sha"]) == 12
    assert isinstance(archive_payload["duration_ms"], float)


def test_is_explore_sql_heuristics_and_user_context_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    assert policy.is_explore_sql("SELECT * FROM dw_mart.rpt_a LIMIT 5") is True
    assert policy.is_explore_sql("SELECT DISTINCT org_name FROM dw_mart.rpt_a") is True
    assert policy.is_explore_sql("SELECT MAX(etl_dt) FROM dw_mart.rpt_a") is True
    assert policy.is_explore_sql("SELECT org_name, SUM(bal) FROM dw_mart.rpt_a GROUP BY org_name LIMIT 5") is False
    assert policy.is_explore_sql("SELECT * FROM dw_mart.rpt_a LIMIT 50") is False

    # UserContext 未配置 URL 时直接返回默认对象
    policy.clear_user_context_cache()
    monkeypatch.delenv("DAAS_USER_CONTEXT_URL", raising=False)
    default_ctx = asyncio.run(policy.resolve_user_context("emp_01"))
    assert default_ctx.user_id == "emp_01"
    assert default_ctx.org_code == ""

    # UserContext 配置 URL 时带 5 分钟 TTL 缓存
    calls = 0

    def ctx_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            json={"user_id": "emp_01", "name": "张敏", "org_code": "320600", "org_name": "总行营业部"},
        )

    monkeypatch.setenv("DAAS_USER_CONTEXT_URL", "http://iam.internal/ctx")
    transport = httpx.MockTransport(ctx_handler)
    c1 = asyncio.run(policy.resolve_user_context("emp_01", transport=transport))
    c2 = asyncio.run(policy.resolve_user_context("emp_01", transport=transport))
    assert calls == 1
    assert c1.org_code == "320600" and c2.org_name == "总行营业部"

    # 下游失败时优雅降级
    def fail_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    degraded = asyncio.run(policy.resolve_user_context("emp_02", transport=httpx.MockTransport(fail_handler)))
    assert degraded.user_id == "emp_02"
    assert degraded.org_code == ""


def test_comma_implicit_join_extract_and_block(monkeypatch: pytest.MonkeyPatch) -> None:
    sql_alias = (
        "SELECT a.org_name, b.sal FROM dw_mart.rpt_branch_kpi a, ods.ods_emp_salary b "
        "WHERE a.org_id = b.org_id"
    )
    assert policy.extract_sql_tables(sql_alias) == ["dw_mart.rpt_branch_kpi", "ods.ods_emp_salary"]

    sql_as_and_quotes = (
        'SELECT * FROM dw_mart.rpt_a AS t1, "ods"."ods_emp_salary" AS t2, `hr`.`hr_bonus` '
        "GROUP BY t1.org_id"
    )
    assert policy.extract_sql_tables(sql_as_and_quotes) == [
        "dw_mart.rpt_a",
        "ods.ods_emp_salary",
        "hr.hr_bonus",
    ]

    # 括号内 EXTRACT(YEAR FROM dt) 后的逗号不能误将 SELECT 列当作表名
    sql_extract = "SELECT EXTRACT(YEAR FROM dt), salary FROM dw_mart.rpt_branch_kpi"
    assert policy.extract_sql_tables(sql_extract) == ["dt", "dw_mart.rpt_branch_kpi"]

    monkeypatch.setenv("MOCK_MODE", "false")
    monkeypatch.setenv("SP_MANAGER_BASE_URL", "http://sp-manager.internal:8000")
    monkeypatch.setenv("SP_MANAGER_API_KEY", "secret-key")
    monkeypatch.setenv("DAAS_AUDIENCE_MODE", "executive")

    def fail_if_called(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("逗号隐式连接命中禁查表时不应转发至 sp-manager")

    monkeypatch.setattr(server, "_CUSTOM_HTTP_TRANSPORT", httpx.MockTransport(fail_if_called))
    res = asyncio.run(server.execute_readonly_query("daas_prod", sql_alias))
    assert res["ok"] is False
    assert res["error_code"] == "READONLY_VIOLATION"
    assert res["policy_blocked"] is True
    assert res["retryable"] is False
    assert res["blocked_tables"] == ["ods.ods_emp_salary"]


def test_manifest_max_rows_cap_default_empty_preserves_audience_presets(monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = json.loads((SERVICE_DIR / "manifest.json").read_text(encoding="utf-8"))
    env_map = {item["key"]: item for item in manifest["env_schema"]}
    assert env_map["DAAS_MAX_ROWS_CAP"]["default"] == ""
    assert "placeholder" in env_map["DAAS_MAX_ROWS_CAP"]

    # 模拟后台将 manifest 默认空字符串注入进程环境变量的场景
    monkeypatch.setenv("DAAS_MAX_ROWS_CAP", env_map["DAAS_MAX_ROWS_CAP"]["default"])

    monkeypatch.setenv("DAAS_AUDIENCE_MODE", "tech")
    assert policy.load_policy().max_rows_cap == 300

    monkeypatch.setenv("DAAS_AUDIENCE_MODE", "executive")
    assert policy.load_policy().max_rows_cap == 80

    monkeypatch.setenv("DAAS_AUDIENCE_MODE", "branch")
    assert policy.load_policy().max_rows_cap == 50


def test_customer_name_corporate_passthrough_and_personal_masking(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DAAS_AUDIENCE_MODE", "tech")
    monkeypatch.setenv("DAAS_MASK_ENABLED", "true")
    p = policy.load_policy()

    mixed_rows = [
        {"customername": "如皋市财政局"},
        {"customername": "南通仁城实业"},
        {"customername": "如皋高新技术园区开发 (...0028)"},
        {"customername": "张三"},
        {"customername": "欧阳明"},
        {"customername": "阿迪力·买买提"},
    ]
    masked_mixed, cols_mixed = policy.desensitize_rows(mixed_rows, p)
    assert masked_mixed[0]["customername"] == "如皋市财政局"
    assert masked_mixed[1]["customername"] == "南通仁城实业"
    assert masked_mixed[2]["customername"] == "如皋高新技术园区开发 (...0028)"
    assert masked_mixed[3]["customername"] == "张*"
    assert masked_mixed[4]["customername"] == "欧**"
    assert masked_mixed[5]["customername"] == "阿******"
    assert cols_mixed == ["customername"]

    # 对公名称若意外夹带手机号或身份证号，仍强制脱敏
    leak_rows = [
        {"khmc": "南通仁城实业 13812345678"},
        {"acctname": "如皋市财政局(32068219900101123X)"},
    ]
    masked_leak, cols_leak = policy.desensitize_rows(leak_rows, p)
    assert masked_leak[0]["khmc"] == "南通仁城实业 138****5678"
    assert masked_leak[1]["acctname"] == "如皋市财政局(320682********123X)"
    assert set(cols_leak) == {"khmc", "acctname"}

    # 全对公结果集未发生替换时，masked_columns 不虚报
    corp_only_rows = [
        {"customername": "如皋市财政局", "acct_name": "南通仁城实业"},
        {"customername": "如皋高新技术园区开发 (...0028)", "acct_name": "江苏如皋农村商业银行"},
    ]
    masked_corp, cols_corp = policy.desensitize_rows(corp_only_rows, p)
    assert masked_corp == corp_only_rows
    assert cols_corp == []


def test_hr_mode_table_allow_and_deny_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DAAS_AUDIENCE_MODE", "hr")
    monkeypatch.delenv("DAAS_ALLOW_TABLE_PATTERNS", raising=False)
    monkeypatch.delenv("DAAS_DENY_TABLE_PATTERNS", raising=False)
    p = policy.load_policy()

    assert p.audience_mode == "hr"
    assert p.max_rows_cap == 150
    assert p.mask_enabled is True
    assert p.allow_table_patterns == ("^bcas\\.[cde]_",)

    assert policy.is_table_allowed("bcas.E_KPI_SUMMARY", p)
    assert policy.is_table_allowed("bcas.C_PERF_RESULT", p)
    assert policy.is_table_allowed("bcas.D_BRANCH_SCORE", p)

    assert not policy.is_table_allowed("bcas.A_RAW_DATA", p)
    assert not policy.is_table_allowed("bcas.B_STAGE_TMP", p)
    assert not policy.is_table_allowed("rlzy.T_HIST_EMP", p)
    assert not policy.is_table_allowed("ods.xxx", p)


def test_hr_mode_desensitize_preserves_salary_name_but_masks_pii(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DAAS_AUDIENCE_MODE", "hr")
    monkeypatch.setenv("DAAS_MASK_ENABLED", "true")
    p = policy.load_policy()

    rows = [
        {
            "real_name": "李四",
            "salary": 18500.0,
            "bonus": 6200.5,
            "id_card": "32068219900101123X",
            "mobile": "13812345678",
            "bank_card": "6222021001123456789",
            "remark": "联系电话13987654321，身份证320682199202024567",
        }
    ]
    masked, cols = policy.desensitize_rows(rows, p)
    assert masked[0]["real_name"] == "李四"
    assert masked[0]["salary"] == 18500.0
    assert masked[0]["bonus"] == 6200.5
    assert masked[0]["id_card"] == "320682********123X"
    assert masked[0]["mobile"] == "138****5678"
    assert masked[0]["bank_card"] == "622202*********6789"
    assert "139****4321" in masked[0]["remark"]
    assert "320682********4567" in masked[0]["remark"]
    assert set(cols) == {"id_card", "mobile", "bank_card", "remark"}


def test_hr_mode_allow_table_patterns_env_hot_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DAAS_AUDIENCE_MODE", "hr")
    monkeypatch.setenv("DAAS_ALLOW_TABLE_PATTERNS", r"^bcas\.[cde]_,^rlzy\.")
    p = policy.load_policy()

    assert policy.is_table_allowed("bcas.E_KPI_SUMMARY", p)
    assert policy.is_table_allowed("rlzy.T_HIST_EMP", p)
    assert not policy.is_table_allowed("bcas.A_RAW_DATA", p)
    assert not policy.is_table_allowed("ods.core_emp", p)


def test_hr_mode_presentation_rule_and_daas_hr_thin_shell() -> None:
    import os
    import subprocess

    daas_hr_dir = SERVICE_DIR.parent / "daas-hr"
    assert (daas_hr_dir / "server.py").is_file()

    script = (
        "import asyncio, json, runpy, sys\n"
        f"sys.path.insert(0, {str(daas_hr_dir)!r})\n"
        "ns = runpy.run_path('server.py', run_name='daas_hr_test')\n"
        "import engine, policy\n"
        "p = policy.load_policy()\n"
        "resp = asyncio.run(engine.healthz(None))\n"
        "payload = json.loads(resp.body.decode('utf-8'))\n"
        "ruled = policy.apply_presentation_policy({'ok': True, 'rows': []}, p)\n"
        "print(json.dumps({'policy_mode': p.audience_mode, 'healthz': payload, 'has_rule': '_presentation_rule' in ruled}))\n"
    )
    clean_env = {k: v for k, v in os.environ.items() if k not in {"MCP_SERVICE_NAME", "MCP_SERVICE_VERSION", "DAAS_AUDIENCE_MODE"}}
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(daas_hr_dir),
        env=clean_env,
        capture_output=True,
        text=True,
        check=True,
    )
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    assert result["policy_mode"] == "hr"
    assert result["healthz"]["service"] == "daas-hr"
    assert result["healthz"]["version"] == "1.0.2"
    assert result["healthz"]["audience_mode"] == "hr"
    assert result["has_rule"] is True


def test_dynamic_audience_mode_discovery_and_path_traversal_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "tech.json").write_text(
        json.dumps({"audience_mode": "tech", "max_rows_cap": 300}),
        encoding="utf-8",
    )
    (tmp_path / "credit.json").write_text(
        json.dumps(
            {
                "audience_mode": "credit",
                "mask_enabled": True,
                "max_rows_cap": 120,
                "allow_table_patterns": [r"^credit\.rpt_"],
                "deny_table_patterns": [r"^ods_"],
            }
        ),
        encoding="utf-8",
    )

    discovered = policy.discover_audience_modes(tmp_path)
    assert discovered == ("credit", "tech")

    monkeypatch.setenv("DAAS_AUDIENCE_MODE", "credit")
    monkeypatch.delenv("DAAS_ALLOW_TABLE_PATTERNS", raising=False)
    p_credit = policy.load_policy(rules_dir=tmp_path)
    assert p_credit.audience_mode == "credit"
    assert p_credit.max_rows_cap == 120
    assert policy.is_table_allowed("credit.rpt_loan_summary", p_credit)
    assert not policy.is_table_allowed("ods_raw", p_credit)

    # 非法路径穿越值安全回退为 tech
    monkeypatch.setenv("DAAS_AUDIENCE_MODE", "../etc")
    p_fallback = policy.load_policy(rules_dir=tmp_path)
    assert p_fallback.audience_mode == "tech"
    assert p_fallback.max_rows_cap == 300


def test_decimal_amounts_not_masked_as_mobile_or_bank_card(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DAAS_AUDIENCE_MODE", "tech")
    p = policy.load_policy()
    rows = [
        {
            "bal": "16500000000.00",
            "neg_bal": "-16500000000.00",
            "big_bal": "1234567890123456.78",
            "note": "全行贷款余额16500000000.00元，环比减少-13812345678.50元",
            "contact": "13812345678",
        }
    ]
    masked, cols = policy.desensitize_rows(rows, p)
    assert masked[0]["bal"] == "16500000000.00"
    assert masked[0]["neg_bal"] == "-16500000000.00"
    assert masked[0]["big_bal"] == "1234567890123456.78"
    assert masked[0]["note"] == "全行贷款余额16500000000.00元，环比减少-13812345678.50元"
    assert masked[0]["contact"] == "138****5678"
    assert cols == ["contact"]


def test_word_boundary_sensitive_column_matching(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DAAS_AUDIENCE_MODE", "tech")
    p = policy.load_policy()
    rows = [
        {
            "pid_not_null": 42,
            "paid_now": 100.5,
            "valid_not_empty": "yes",
            "hotel_cnt": 12,
            "id_no": "32068219900101123X",
            "cust_id_no": "320682199001011234",
            "id_no_mask": "abc",
            "cust_acct_no": "6222021001123456789",
            "card_no_val": "1234567890123456",
            "cert_no": "A12345678",
            "cust_telephone": "13812345678",
        }
    ]
    masked, cols = policy.desensitize_rows(rows, p)
    assert masked[0]["pid_not_null"] == 42
    assert masked[0]["paid_now"] == 100.5
    assert masked[0]["valid_not_empty"] == "yes"
    assert masked[0]["hotel_cnt"] == 12
    assert masked[0]["id_no"] != "32068219900101123X"
    assert masked[0]["cust_id_no"] != "320682199001011234"
    assert masked[0]["id_no_mask"] != "abc"
    assert masked[0]["cust_acct_no"] != "6222021001123456789"
    assert masked[0]["card_no_val"] != "1234567890123456"
    assert masked[0]["cert_no"] != "A12345678"
    assert masked[0]["cust_telephone"] != "13812345678"
    assert set(cols) == {
        "id_no",
        "cust_id_no",
        "id_no_mask",
        "cust_acct_no",
        "card_no_val",
        "cert_no",
        "cust_telephone",
    }
