# -*- coding: utf-8 -*-
"""ticm-query v1.0.0 核心单元测试（unittest，同时兼容 pytest）。"""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path

SERVICE_DIR = Path(__file__).resolve().parent.parent
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

import calibers  # noqa: E402
import db  # noqa: E402
import ticm_live  # noqa: E402


class TestTicmQueryCore(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_env = dict(os.environ)
        os.environ["MOCK_MODE"] = "true"
        os.environ["TICM_PROFILE"] = "rugao"
        os.environ["ENABLE_LIVE_TICM"] = "false"

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._orig_env)

    def test_manifest_ach_schema_and_secrets(self) -> None:
        manifest = json.loads((SERVICE_DIR / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["service_id"], "ticm-query")
        self.assertEqual(manifest["version"], "1.2.5")
        self.assertEqual(manifest["entrypoint"], "server.py")
        self.assertEqual(manifest["transport"], "streamable-http")
        self.assertEqual(manifest["health_check"], "/healthz")
        self.assertIsInstance(manifest["credential_schema"], dict)
        self.assertIs(manifest["credential_schema"].get("enabled"), True)
        self.assertEqual(len(manifest["tools"]), 12)
        l1_tools = [t for t in manifest["tools"] if t["risk_level"] == "L1"]
        l2_tools = [t for t in manifest["tools"] if t["risk_level"] == "L2"]
        self.assertEqual(len(l1_tools), 9)
        self.assertEqual(len(l2_tools), 3)
        for tool in l1_tools:
            self.assertFalse(tool["requires_confirmation"])
        prepare_tool = next(t for t in l2_tools if t["name"] == "prepare_bond_deal_import")
        self.assertFalse(prepare_tool["requires_confirmation"])
        self.assertTrue(prepare_tool["requires_credentials"])
        submit_tool = next(t for t in l2_tools if t["name"] == "submit_bond_deal_import")
        self.assertTrue(submit_tool["requires_confirmation"])
        self.assertTrue(submit_tool["requires_credentials"])

        env_by_key = {item["key"]: item for item in manifest["env_schema"]}
        self.assertEqual(env_by_key["MOCK_MODE"]["default"], "false")
        self.assertEqual(env_by_key["TICM_PROFILE"]["type"], "select")
        self.assertEqual(env_by_key["TICM_PROFILE"]["options"], ["rugao", "generic"])
        self.assertEqual(env_by_key["NEW_TICM_ENV"]["type"], "select")
        self.assertEqual(env_by_key["NEW_TICM_ENV"]["options"], ["prod", "test"])
        self.assertEqual(env_by_key["NEW_TICM_VERIFY_SSL"]["type"], "boolean")
        self.assertEqual(env_by_key["NEW_TICM_VERIFY_SSL"]["default"], "true")
        for num_key in ("TICM_DB_PORT", "TICM_TIMEOUT_SECONDS", "TICM_MAX_LIVE_DAYS", "TICM_MAX_ROWS"):
            self.assertEqual(env_by_key[num_key]["type"], "number")
        for secret_key in ("TICM_DB_PASSWORD", "NEW_TICM_PASSWORD", "NEW_TICM_SIGN_KEY"):
            self.assertEqual(env_by_key[secret_key]["type"], "password")
            self.assertTrue(env_by_key[secret_key]["secret"], f"{secret_key} must be secret=true")

    def test_sm3_standard_vector_and_dual_layer_sign(self) -> None:
        # GB/T 32905-2016 标准测试向量: SM3("abc")
        expected_abc = "66c7f0f462eeedd9d1f2d46bdc10e4e24167c4875cf2f7a2297da02b8f4ba8e0"
        self.assertEqual(ticm_live.sm3_pure(b"abc"), expected_abc)
        self.assertEqual(ticm_live.sm3_hex(b"abc"), expected_abc)

        # 验证双层签名：SM3(key || hex(SM3(token || body)))
        body = b'{"a":1}'
        sign = ticm_live.compute_ticm_sign("test_key", "POST", "/ticm/test", body_bytes=body, token="tok123")
        expected_inner = ticm_live.sm3_pure(b'tok123{"a":1}')
        expected_sign = ticm_live.sm3_pure(b"test_key" + expected_inner.encode("ascii"))
        self.assertEqual(sign, expected_sign)
        self.assertEqual(len(sign), 64)

        # GET 排序参数签名
        s1 = ticm_live.compute_ticm_sign("k", "GET", "/ticm/p?b=2&a=1", token="t")
        s2 = ticm_live.compute_ticm_sign("k", "GET", "/ticm/p?a=1&b=2", token="t")
        self.assertEqual(s1, s2)

        # 缺失签名密钥拒绝
        with self.assertRaises(ticm_live.TICMAuthError):
            ticm_live.compute_ticm_sign("", "POST", "/ticm/test", body_bytes=body)

    def test_live_page_records_and_empty_data_policy(self) -> None:
        # other_invest 首屏合法 data=null 契约
        rows, total, info = ticm_live.page_records(
            {"code": "000", "data": None, "message": "其他投资明细表查询"},
            module="other_invest",
            page_no=1,
        )
        self.assertEqual(rows, [])
        self.assertEqual(total, 0)
        self.assertTrue(info["emptyDataAdopted"])

        # 非白名单模块 data=null 必须报错
        with self.assertRaises(ticm_live.TICMError):
            ticm_live.page_records(
                {"code": "000", "data": None, "message": "其他投资明细表查询"},
                module="bond_invest",
                page_no=1,
            )

        # 第 2 页 data=null 必须报错
        with self.assertRaises(ticm_live.TICMError):
            ticm_live.page_records(
                {"code": "000", "data": None, "message": "其他投资明细表查询"},
                module="other_invest",
                page_no=2,
            )

        # 脱敏函数必须抹去长数字与令牌
        sanitized = ticm_live.sanitize_message("token=abc123456789xyz card=6222021234567890")
        self.assertNotIn("abc123456789xyz", sanitized)
        self.assertNotIn("6222021234567890", sanitized)

    def test_date_and_group_by_validation_guards(self) -> None:
        self.assertEqual(calibers.validate_date("2026-11-12"), "2026-11-12")
        for bad in ("2026-11-12; DROP TABLE x", "2026/11/12", "not-a-date", ""):
            with self.assertRaises(ValueError):
                calibers.validate_date(bad)

        repo = db.TICMRepository()
        with self.assertRaises(ValueError):
            repo.query_bond_balance(group_by="1; DROP TABLE report_inv_his")
        with self.assertRaises(ValueError):
            repo.query_balance_summary(caliber="unknown")

    def test_mock_visible_vs_template_and_b1_b2_b3_warnings(self) -> None:
        repo = db.TICMRepository()

        fresh = repo.check_data_freshness()
        self.assertTrue(fresh["success"])
        self.assertEqual(fresh["summary"]["modules_total"], 8)

        vis = repo.query_balance_summary(caliber="visible")
        tpl = repo.query_balance_summary(caliber="template")
        self.assertIn("市值（元） - 投资余额 + 公允价值变动", vis["caliber"]["floating_profit_formula"])
        self.assertIn("市值（元） - 摊余成本", tpl["caliber"]["floating_profit_formula"])
        # 确认两套口径返回结果不同（不会混用）
        self.assertNotEqual(vis["summary"]["total_floating_profit"], tpl["summary"]["total_floating_profit"])

        inc = repo.query_investment_income(year="2026", group_by="摘要")
        self.assertTrue(inc["success"])
        self.assertEqual(inc["summary"]["manual_tax_rows"], 1)
        joined_warnings = " ".join(inc.get("warnings") or [])
        self.assertIn("B1", joined_warnings)
        self.assertIn("B2", joined_warnings)

    def test_mock_trade_ledger_lifecycle_and_generic_profile_block(self) -> None:
        repo = db.TICMRepository()

        ledger = repo.query_trade_ledger(view="summary")
        self.assertTrue(ledger["success"])
        self.assertGreaterEqual(len(ledger["rows"]), 1)

        trace = repo.trace_bond_lifecycle(secid="240210")
        self.assertTrue(trace["success"])
        self.assertEqual(trace["summary"]["reversed_entries_count"], 1)
        self.assertTrue(any(e["flag"] == "2" for e in trace["data"]["entries"]))

        # generic 模式禁止调用本行 MySQL 工具
        os.environ["TICM_PROFILE"] = "generic"
        generic_repo = db.TICMRepository()
        with self.assertRaises(PermissionError):
            generic_repo.query_bond_balance()

    def test_build_payload_accrual_locks_sort_and_requires_org_ids(self) -> None:
        with self.assertRaises(ticm_live.TICMAuthError):
            ticm_live.build_payload("bond_invest", org_ids=[], start_date="2026-11-12", end_date="2026-11-12")
        payload = ticm_live.build_payload("accrual", org_ids=["320682001"], start_date="2026-11-01", end_date="2026-11-12")
        self.assertEqual(payload["page"]["pageSize"], 25)
        self.assertEqual(payload["page"]["sort"], "ID")
        self.assertEqual(payload["page"]["direction"], "asc")

    def test_dynamic_env_and_fetch_max_rows_early_stop(self) -> None:
        # 1. MOCK_MODE 默认回退 False 且支持运行期动态切换
        os.environ.pop("MOCK_MODE", None)
        repo = db.TICMRepository()
        self.assertFalse(repo.mock_mode)
        os.environ["MOCK_MODE"] = "true"
        self.assertTrue(repo.mock_mode)

        # 2. build_envelope 同时包含 ok 与 success
        env_ok = calibers.build_envelope(source="test_src", rows=[{"a": 1}])
        self.assertTrue(env_ok["ok"])
        self.assertTrue(env_ok["success"])

        # 3. SQL_TRADE_LEDGER_SUMMARY 不再硬编码真实员工姓名
        self.assertNotIn("蒋真", calibers.SQL_TRADE_LEDGER_SUMMARY)
        self.assertNotIn("秦晗", calibers.SQL_TRADE_LEDGER_SUMMARY)

        # 4. fetch_module 传入 max_rows 时拉满足够页数即提前停止，不拉满剩余页
        os.environ["NEW_TICM_ORG_IDS"] = "320682001"
        os.environ["NEW_TICM_VERIFY_SSL"] = "false"
        client = ticm_live.LiveTICMClient()
        self.assertFalse(client.verify_ssl)
        calls: list[int] = []

        def fake_send(_method: str, _path: str, **kwargs):
            pno = kwargs["payload"]["page"]["pageNo"]
            calls.append(pno)
            return {
                "code": "000",
                "data": {
                    "total": 10,
                    "list": [{"bondCode": f"B{pno}_{i}"} for i in range(3)],
                },
            }

        client._send_with_reauth = fake_send  # type: ignore[method-assign]
        rows, meta = client.fetch_module(
            "bond_invest",
            start_date="2026-11-12",
            end_date="2026-11-12",
            max_rows=5,
        )
        self.assertEqual(len(rows), 5)
        self.assertEqual(calls, [1, 2])
        self.assertTrue(meta["truncated"])


class TestTicmBondImport(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_env = os.environ.copy()
        import tempfile

        self._tmp_dir = tempfile.TemporaryDirectory()
        os.environ["TICM_LEDGER_DB_PATH"] = str(Path(self._tmp_dir.name) / "ledger.db")
        os.environ["MOCK_MODE"] = "true"
        os.environ["NEW_TICM_BASE_URL"] = "https://ticm.local"
        os.environ["NEW_TICM_SIGN_KEY"] = "test-sign-key"
        os.environ["NEW_TICM_USERID"] = "public_ro"
        os.environ["NEW_TICM_PASSWORD"] = "public_pwd"

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._orig_env)
        self._tmp_dir.cleanup()

    def test_xlsx_and_raw_texts_29col_counterparty_and_hold(self) -> None:
        import base64
        import io
        from datetime import datetime
        import openpyxl
        import bond_import

        # 1. 构造 service_jrscb 风格 .xlsx（含买入已映射、买入全角括号规范化、卖出、未映射对手方）
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["成交时间", "代码", "本方方向", "本方交易员", "对手方", "净价", "券面总额(万)", "清算速度", "成交编号", "本方", "对手方交易员"])
        ws.append(["2026-12-09 10:00:00", "240011", "买入", "张三", "渣打中国", 101.25, 3000, "T+1", "CBT20261209001", "本行", "王五"])
        ws.append(["2026-12-09 10:05:00", "240210", "卖出", "李四", "兴业银行", 99.80, 5000, "T+0", "CBT20261209002", "本行", "赵六"])
        ws.append(["2026-12-09 10:10:00", "240015", "买入", "张三", "未知神秘机构XYZ", 100.0, 1000, "T+1", "CBT20261209003", "本行", "甲"])
        buf = io.BytesIO()
        wb.save(buf)
        xlsx_b64 = base64.b64encode(buf.getvalue()).decode("ascii")

        ledger = bond_import.BondImportLedger()
        prep = bond_import.prepare_bond_deal_import_flow(
            hub_user_id="emp_a",
            ledger=ledger,
            xlsx_base64=xlsx_b64,
        )
        self.assertEqual(prep["status"], "ready")
        self.assertEqual(prep["ready_count"], 3)
        self.assertEqual(prep["hold_count"], 0)
        self.assertTrue(prep["has_sell_deals"])
        self.assertEqual(prep["unmapped_counterparties"], ["未知神秘机构XYZ"])

        r_buy, r_sell, r_unmapped = prep["preview_rows"]
        self.assertEqual(r_unmapped["对手方*"], "未知神秘机构XYZ")
        self.assertIn("未命中内置对手方映射", r_unmapped["review_note"])
        self.assertEqual(r_buy["对手方*"], "渣打银行(中国)有限公司")  # 全角括号转英文半角
        self.assertEqual(r_buy["投资组合*"], "其他债权投资-张三")
        self.assertEqual(r_buy["指定为FVTPL"], "否")
        self.assertEqual(r_buy["业务模式"], "收取合同现金流量和出售")
        self.assertEqual(r_buy["金融资产分类"], "FVOCI")
        self.assertEqual(r_buy["卖空券面（万元）"], "")

        self.assertEqual(r_sell["投资组合*"], bond_import.DEFAULT_SELL_PORTFOLIO)
        self.assertEqual(r_sell["卖空券面（万元）"], 5000.0)
        self.assertEqual(r_sell["金融资产分类"], "")
        self.assertIn("[复核]", r_sell["review_note"])

        # 验证 openpyxl 生成的 29 列 .xlsx 格式
        out_bytes = bond_import.build_import_xlsx_bytes(prep["preview_rows"])
        out_wb = openpyxl.load_workbook(io.BytesIO(out_bytes))
        self.assertEqual(out_wb.sheetnames, ["债券交易导入"])
        out_ws = out_wb["债券交易导入"]
        self.assertEqual(tuple(c.value for c in out_ws[1]), bond_import.EXPORT_COLUMNS_29)
        self.assertEqual(out_ws.cell(2, 1).value, "1")
        self.assertIsInstance(out_ws.cell(2, 12).value, datetime)
        self.assertEqual(out_ws.cell(2, 12).number_format, "YYYY/MM/DD")

        # 2. raw_texts 批量输入（自动推算 T+0 / T+1）
        raw1 = (
            "成交编号：CBT20261209010\n成交日期：2026-12-09\n结算日：2026-12-09\n"
            "本方方向：买入\n债券代码：240018\n净价：100.5\n券面总额(万)：2000\n"
            "对手方：江苏银行\n本方交易员：张三\n"
        )
        prep_raw = bond_import.prepare_bond_deal_import_flow(
            hub_user_id="emp_a",
            ledger=ledger,
            raw_texts=[raw1],
        )
        self.assertEqual(prep_raw["status"], "ready")
        self.assertEqual(prep_raw["preview_rows"][0]["清算速度*"], "T+0")
        self.assertEqual(prep_raw["preview_rows"][0]["对手方*"], "江苏银行股份有限公司")

    def test_credential_isolation_and_multiuser_token_cache(self) -> None:
        from unittest.mock import patch
        import ticm_live

        # 1. 只读操作未绑定个人凭据时无缝兜底公共 NEW_TICM_*
        with patch.object(ticm_live, "get_hub_http_headers", return_value={}):
            uid, pwd = ticm_live.resolve_ticm_credentials(require_personal=False)
            self.assertEqual((uid, pwd), ("public_ro", "public_pwd"))

            # 写入操作强制拒绝公共账号兜底
            with self.assertRaises(ticm_live.TICMError) as ctx:
                ticm_live.resolve_ticm_credentials(require_personal=True)
            self.assertEqual(ctx.exception.error_code, "INVALID_CREDENTIALS")
            self.assertIn("One工作台", str(ctx.exception))

        # 2. 绑定个人凭据时优先使用个人账号
        hdrs = {"x-hub-user-credentials": json.dumps({"ticm_userid": "u_alice", "ticm_password": "p_alice"})}
        with patch.object(ticm_live, "get_hub_http_headers", return_value=hdrs):
            self.assertEqual(ticm_live.resolve_ticm_credentials(require_personal=True), ("u_alice", "p_alice"))

        # 3. 多用户 token 缓存严格按 (base_url, userid) 隔离
        client = ticm_live.LiveTICMClient()
        client.set_token_for("u_alice", "tok_alice")
        client.set_token_for("u_bob", "tok_bob")
        self.assertEqual(client.get_token_for("u_alice"), "tok_alice")
        self.assertEqual(client.get_token_for("u_bob"), "tok_bob")


    def test_deals_explicit_portfolio_and_accounting_overrides(self) -> None:
        import bond_import
        ledger = bond_import.BondImportLedger()
        prep = bond_import.prepare_bond_deal_import_flow(
            hub_user_id="emp_override",
            ledger=ledger,
            deals=[
                {
                    "成交时间": "2026-12-11 15:00:07",
                    "代码": "2605254",
                    "本方方向": "买入",
                    "本方交易员": "陈萌萌",
                    "对手方": "工银瑞信基金管理有限公司",
                    "净价": 105.2055,
                    "券面总额(万)": 3000,
                    "清算速度": "T+0",
                    "成交编号": "CBT20261211311543",
                    "投资组合": "320622900-BOND-江苏如皋农村商业银行股份有限公司-债券投资",
                    "金融资产分类": "AC",
                    "业务模式": "收取合同现金流量",
                    "指定为FVTPL": "否",
                    "申请事由": "地方债配置买入",
                }
            ],
        )
        self.assertEqual(prep["status"], "ready")
        self.assertEqual(prep["ready_count"], 1)
        row = prep["preview_rows"][0]
        self.assertEqual(row["投资组合*"], "320622900-BOND-江苏如皋农村商业银行股份有限公司-债券投资")
        self.assertEqual(row["金融资产分类"], "AC")
        self.assertEqual(row["业务模式"], "收取合同现金流量")
        self.assertEqual(row["指定为FVTPL"], "否")
        self.assertEqual(row["申请事由*"], "地方债配置买入")
        self.assertEqual(row["对手方*"], "工银瑞信基金管理有限公司")

    def test_submit_sppi_retry_freeze_noop_and_token_ownership(self) -> None:
        from unittest.mock import patch
        import httpx
        import bond_import
        import ticm_live

        ledger = bond_import.BondImportLedger()
        deals = [
            {
                "deal_id": "CBT_SPPI_1",
                "trade_date": "2026-12-09",
                "bond_code": "240011",
                "direction": "买入",
                "trader": "张三",
                "counterparty": "江苏银行",
                "net_price": 100.2,
                "amount_wan": 1000,
                "settle_speed": "T+1",
            },
            {
                "deal_id": "CBT_OK_2",
                "trade_date": "2026-12-09",
                "bond_code": "240210",
                "direction": "买入",
                "trader": "张三",
                "counterparty": "南京银行",
                "net_price": 101.0,
                "amount_wan": 2000,
                "settle_speed": "T+1",
            },
        ]
        prep = bond_import.prepare_bond_deal_import_flow(hub_user_id="emp_a", ledger=ledger, deals=deals)
        tok = prep["confirm_token"]

        # 1. 越权拦截：emp_b 尝试使用 emp_a 的 confirm_token
        hdrs_b = {"x-hub-user-credentials": json.dumps({"ticm_userid": "ticm_b", "ticm_password": "pw_b"})}
        with patch.object(ticm_live, "get_hub_http_headers", return_value=hdrs_b):
            with self.assertRaises(ticm_live.TICMError) as ctx_forbid:
                bond_import.submit_bond_deal_import_flow(
                    hub_user_id="emp_b",
                    ledger=ledger,
                    live_client=ticm_live.LiveTICMClient(),
                    confirm_token=tok,
                    explicit_confirm=True,
                    mock_mode=False,
                )
            self.assertEqual(ctx_forbid.exception.error_code, "FORBIDDEN")

        # 2. SPPI 校验失败自动剔除重传 + 仅带 Authorization 不带 Sign + 002 刷新重试
        upload_calls: list[dict] = []
        login_calls: list[str] = []

        def fake_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/user/login"):
                body = json.loads(request.content.decode("utf-8"))
                login_calls.append(body["userid"])
                return httpx.Response(200, json={"code": "000", "data": {"token": f"tok_{len(login_calls)}"}})
            if request.url.path.endswith("/uploadByExcel"):
                upload_calls.append({"headers": dict(request.headers)})
                assert "sign" not in {k.lower() for k in request.headers.keys()}
                assert "authorization" in {k.lower() for k in request.headers.keys()}
                if len(upload_calls) == 1:
                    return httpx.Response(200, json={"code": "002", "message": "token expired"})
                if len(upload_calls) == 2:
                    return httpx.Response(200, json={"code": "001", "message": "第1行债券240011未进行SPPI测试"})
                return httpx.Response(200, json={"code": "000", "message": "导入成功"})
            return httpx.Response(404)

        client = ticm_live.LiveTICMClient()
        client._client = httpx.Client(transport=httpx.MockTransport(fake_handler))
        client._client_sig = (client.timeout, client.verify_ssl)

        hdrs_a = {"x-hub-user-credentials": json.dumps({"ticm_userid": "ticm_a", "ticm_password": "pw_a"})}
        with patch.object(ticm_live, "get_hub_http_headers", return_value=hdrs_a):
            res = bond_import.submit_bond_deal_import_flow(
                hub_user_id="emp_a",
                ledger=ledger,
                live_client=client,
                confirm_token=tok,
                explicit_confirm=True,
                mock_mode=False,
            )
        self.assertEqual(res["status"], "partial_imported")
        self.assertEqual(res["imported_deal_ids"], ["CBT_OK_2"])
        self.assertEqual(res["sppi_held_deal_ids"], ["CBT_SPPI_1"])
        self.assertEqual(len(login_calls), 2)

        # 3. 已导入的 CBT_OK_2 再次 prepare 必须防重跳过（noop）
        prep_again = bond_import.prepare_bond_deal_import_flow(
            hub_user_id="emp_a",
            ledger=ledger,
            deals=[deals[1]],
        )
        self.assertEqual(prep_again["status"], "noop")
        self.assertEqual(prep_again["skipped_count"], 1)

        # 4. 非 JSON 响应 -> 强制冻结写入 manual 台账
        def non_json_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/user/login"):
                return httpx.Response(200, json={"code": "000", "data": {"token": "tok_freeze"}})
            return httpx.Response(200, text="<html>502 Bad Gateway</html>")

        client2 = ticm_live.LiveTICMClient()
        client2._client = httpx.Client(transport=httpx.MockTransport(non_json_handler))
        client2._client_sig = (client2.timeout, client2.verify_ssl)

        prep_freeze = bond_import.prepare_bond_deal_import_flow(
            hub_user_id="emp_a",
            ledger=ledger,
            deals=[{**deals[1], "deal_id": "CBT_FREEZE_3"}],
        )
        with patch.object(ticm_live, "get_hub_http_headers", return_value=hdrs_a):
            res_freeze = bond_import.submit_bond_deal_import_flow(
                hub_user_id="emp_a",
                ledger=ledger,
                live_client=client2,
                confirm_token=prep_freeze["confirm_token"],
                explicit_confirm=True,
                mock_mode=False,
            )
        self.assertEqual(res_freeze["status"], "manual_frozen")
        self.assertIn("严禁重复导入", res_freeze["message"])
        manual_recs = ledger.query_records(hub_user_id="emp_a", status="manual")
        self.assertEqual(manual_recs[0]["deal_id"], "CBT_FREEZE_3")

    def test_default_ledger_db_path_detection(self) -> None:
        import tempfile
        from unittest.mock import patch
        import bond_import

        with tempfile.TemporaryDirectory() as tmp:
            container_dir = Path(tmp) / "app_data"
            container_dir.mkdir(parents=True)
            resolved = bond_import.resolve_default_ledger_db(container_data_dir=container_dir)
            self.assertEqual(resolved, container_dir / "ticm_bond_import_ledger.db")

            missing_dir = Path(tmp) / "missing_app_data"
            fallback = bond_import.resolve_default_ledger_db(container_data_dir=missing_dir)
            self.assertEqual(fallback, bond_import.DEFAULT_LEDGER_DB)

        # 未显式设置 TICM_LEDGER_DB_PATH 时走 resolve_default_ledger_db()；显式设置时优先用环境变量
        os.environ.pop("TICM_LEDGER_DB_PATH", None)
        with patch.object(bond_import, "resolve_default_ledger_db", return_value=Path("/app/data/ticm_bond_import_ledger.db")):
            self.assertEqual(bond_import.BondImportLedger().db_path, Path("/app/data/ticm_bond_import_ledger.db"))

        os.environ["TICM_LEDGER_DB_PATH"] = "/custom/ledger.db"
        self.assertEqual(bond_import.BondImportLedger().db_path, Path("/custom/ledger.db"))



    def test_fastmcp_import_priority_and_credential_header_compat(self):
        import asyncio
        import server as ticm_server

        srv_text = (SERVICE_DIR / "server.py").read_text(encoding="utf-8")
        self.assertIn("from fastmcp import FastMCP", srv_text)
        self.assertNotIn("mcp.server.fastmcp", srv_text)
        self.assertNotIn("mcp.server.mcpserver", srv_text)
        manifest = json.loads((SERVICE_DIR / "manifest.json").read_text(encoding="utf-8"))
        self.assertIn(f'SERVICE_VERSION = "{manifest["version"]}"', srv_text)

        res = asyncio.run(ticm_server.check_data_freshness())
        self.assertIsInstance(res, dict)
        self.assertTrue(res["success"])

        from unittest.mock import patch
        fallback_hdrs = {"x-hub-user-credentials": json.dumps({"username": "u_legacy", "password": "p_legacy"})}
        with patch.object(ticm_live, "get_hub_http_headers", return_value=fallback_hdrs):
            self.assertEqual(ticm_live.get_personal_ticm_credentials(), ("u_legacy", "p_legacy"))


if __name__ == "__main__":
    unittest.main()
