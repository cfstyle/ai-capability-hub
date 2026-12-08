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
        self.assertEqual(manifest["version"], "1.1.0")
        self.assertEqual(manifest["entrypoint"], "server.py")
        self.assertEqual(manifest["transport"], "streamable-http")
        self.assertEqual(manifest["health_check"], "/healthz")
        self.assertIsInstance(manifest["credential_schema"], dict)
        self.assertIs(manifest["credential_schema"].get("enabled"), False)
        self.assertEqual(len(manifest["tools"]), 9)
        for tool in manifest["tools"]:
            self.assertEqual(tool["risk_level"], "L1")
            self.assertFalse(tool["requires_confirmation"])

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


if __name__ == "__main__":
    unittest.main()
