# -*- coding: utf-8 -*-
"""
如E查 MCP (ruyicha v1.0.0) 核心单元测试。
兼容 pytest 与 python3 -m unittest 运行。
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

SERVICE_DIR = Path(__file__).resolve().parent.parent
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

import dlp  # noqa: E402
import envelope  # noqa: E402
import graph  # noqa: E402
import normalizer  # noqa: E402


class TestRuyichaCore(unittest.TestCase):
    def test_manifest_valid_ach_schema(self) -> None:
        manifest = json.loads((SERVICE_DIR / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["service_id"], "ruyicha")
        self.assertEqual(manifest["version"], "1.1.2")
        self.assertEqual(manifest["entrypoint"], "server.py")
        self.assertEqual(manifest["transport"], "streamable-http")
        self.assertEqual(manifest["health_check"], "/healthz")
        self.assertEqual(len(manifest["tools"]), 7)
        for tool in manifest["tools"]:
            self.assertEqual(tool["risk_level"], "L1")
            self.assertFalse(tool["requires_credentials"])
        self.assertTrue((SERVICE_DIR / "QUICKSTART.md").is_file())
        self.assertTrue((SERVICE_DIR / "CHANGELOG.md").is_file())

    def test_normalizer_and_sql_injection_guard(self) -> None:
        self.assertEqual(normalizer.infer_key_type("91320600566809319W"), ("33", "20", "credit_code"))
        self.assertEqual(normalizer.infer_key_type("320600000259752"), ("34", "30", "reg_no"))
        self.assertEqual(normalizer.infer_key_type("示例科技有限公司"), ("32", "10", "ent_name"))
        self.assertEqual(normalizer.to_fullwidth_parens("示例(江苏)有限公司"), "示例（江苏）有限公司")
        self.assertTrue(normalizer.is_revoked_status("销户"))
        self.assertTrue(normalizer.is_revoked_status("已注销"))
        self.assertFalse(normalizer.is_revoked_status("在营（开业）"))

        wan = normalizer.parse_amount_wan("113579.550000", source_unit="wan")
        yuan_to_wan = normalizer.parse_amount_wan("1135795500.00", source_unit="yuan")
        self.assertEqual(wan["amount"], 113579.55)
        self.assertEqual(yuan_to_wan["amount"], 113579.55)

        for bad in ("a", "测试' OR 1=1--", "测试%公司", "测试;DROP"):
            with self.assertRaises(ValueError):
                normalizer.validate_and_clean_keyword(bad)

    def test_envelope_e2_single_dict_and_empty_list(self) -> None:
        single_resp = {
            "flag": True,
            "data": {
                "data": [
                    {
                        "TOTALCOUNT": "1",
                        "LIST": {"model_1": {"ENTNAME": "示例企业", "CREDITCODE": "91320600566809319W"}},
                    }
                ]
            },
        }
        ok, items, total, note = envelope.unwrap_e2_list(single_resp, "model_1")
        self.assertTrue(ok)
        self.assertEqual(total, 1)
        self.assertEqual(len(items), 1)
        self.assertIsNone(note)

        empty_resp = {
            "flag": True,
            "data": {"data": [{"TOTALCOUNT": "0", "LIST": None}]},
        }
        ok2, items2, total2, _ = envelope.unwrap_e2_list(empty_resp, "model_4")
        self.assertTrue(ok2)
        self.assertEqual(items2, [])
        self.assertEqual(total2, 0)

    def test_envelope_e3_judicial_and_e30003_error(self) -> None:
        fail_resp = {
            "flag": True,
            "data": {"Service": {"Service_Header": {"service_response": {"status": "FAIL", "code": "E30003", "desc": "客户端验证失败"}}}},
        }
        ok, _, err = envelope.unwrap_e3_response(fail_resp)
        self.assertFalse(ok)
        self.assertIn("E30003", err or "")

        ok_resp = {
            "flag": True,
            "data": {
                "Service": {
                    "Service_Header": {"service_response": {"status": "COMPLETE", "code": "000000", "desc": "交易成功"}},
                    "Service_Body": {
                        "response": {
                            "data": {"implement": {"cases": {"c_ah": "(2025)苏执1号", "n_ssdw": "申请执行人"}}}
                        }
                    },
                }
            },
        }
        e3_ok, body, _ = envelope.unwrap_e3_response(ok_resp)
        self.assertTrue(e3_ok)
        cases = envelope.extract_e3_judicial_cases(body)
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0]["c_ah"], "(2025)苏执1号")

    def test_graph_bfs_top_level_edge_type_and_beneficial_owners(self) -> None:
        tdata = {
            "nodes": [
                {"id": "1", "type": "1", "name": "核心企业A", "innode": "true", "properties": {"creditcode": "91320600566809319W"}},
                {"id": "2", "type": "2", "name": "张伟", "properties": {"name": "张伟"}},
                {"id": "3", "type": "1", "name": "关联企业B", "properties": {"creditcode": "91320600567787051A", "entstatus": "在营"}},
            ],
            "edges": [
                {"id": "e1", "source": "1", "target": "2", "type": "2", "properties": {"position_desc": "董事长"}},
                {"id": "e2", "source": "2", "target": "3", "type": "1", "properties": {"conprop": "0.51"}},
            ],
        }
        summary = graph.build_genealogy_summary("核心企业A", tdata, root_credit_code="91320600566809319W")
        self.assertEqual(summary["total_enterprise_paths"], 1)
        self.assertEqual(summary["enterprise_paths"][0]["target_ent"], "关联企业B")
        self.assertIn("任职:董事长", summary["enterprise_paths"][0]["path"])
        self.assertIn("投资 51.0%", summary["enterprise_paths"][0]["path"])

        syr_tdata = {
            "nodes": [
                {"id": "10", "type": "2", "name": "李明", "properties": {"isSYR": "true", "SYRtype": "关键管理人员", "cgzb": None}},
                {"id": "11", "type": "1", "name": "核心企业A", "properties": {}},
            ],
            "edges": [{"id": "e9", "source": "10", "target": "11", "type": "2", "properties": {"position_desc": "董事长"}}],
        }
        owners = graph.extract_beneficial_owners(syr_tdata)
        self.assertEqual(len(owners), 1)
        self.assertEqual(owners[0]["name"], "李明")
        self.assertEqual(owners[0]["positions"], ["董事长"])

    def test_dlp_preserves_public_person_name_and_masks_pii(self) -> None:
        sample = {
            "fr_name": "刘刚",
            "tel": "051387616085",
            "email": "admin@bank.com",
            "remark": "联系13812345678，证件320682199001011234，主机32.13.26.153，版本1.10.2.3.4",
            "channelseq": "SECRET_SEQ",
            "brno": "320682",
        }
        # 默认保留工商公开自然人姓名，强制脱敏电话/邮箱/身份证/内网IP并剔除内部标识
        cleaned = dlp.sanitize_output(sample, mask_person_name=False)
        self.assertEqual(cleaned["fr_name"], "刘刚")
        self.assertEqual(cleaned["tel"], "05138761****")
        self.assertEqual(cleaned["email"], "a***@bank.com")
        self.assertIn("138****5678", cleaned["remark"])
        self.assertIn("320682********1234", cleaned["remark"])
        self.assertIn("<INTERNAL_IP>", cleaned["remark"])
        self.assertIn("1.10.2.3.4", cleaned["remark"])
        self.assertNotIn("channelseq", cleaned)
        self.assertNotIn("brno", cleaned)

        # 开启开关时脱敏自然人姓名
        cleaned_masked = dlp.sanitize_output(sample, mask_person_name=True)
        self.assertEqual(cleaned_masked["fr_name"], "刘*")

    def test_build_echarts_graph_option_and_truncation(self) -> None:
        genealogy = {
            "total_nodes": 5,
            "total_edges": 4,
            "total_enterprise_paths": 4,
            "enterprise_paths": [
                {"target_ent": "乙公司", "hops": 1, "path": "甲公司-(投资 60%)-乙公司"},
                {"target_ent": "丙公司", "hops": 1, "path": "甲公司-(疑似同电话)-丙公司"},
                {"target_ent": "丁公司", "hops": 2, "path": "甲公司-(任职:董事长)-张伟-(投资 40%)-丁公司"},
                {"target_ent": "戊公司", "hops": 2, "path": "甲公司-(疑似同地址)-戊公司"},
            ],
            "truncated": False,
        }
        opt = graph.build_echarts_graph_option("甲公司", genealogy, max_nodes=4, layer=2)
        self.assertEqual(len(opt["series"]), 1)
        self.assertIn("2层穿透 · 5节点/4条边 | 数据来源：如E查 | 制表：", opt["title"]["subtext"])
        series = opt["series"][0]
        self.assertEqual(series["type"], "graph")
        self.assertEqual(series["layout"], "force")
        self.assertEqual(series["top"], 72)
        self.assertFalse(series["layoutAnimation"])
        self.assertEqual(series["force"]["gravity"], 0.18)
        self.assertEqual(series["force"]["repulsion"], 180)
        self.assertEqual(series["force"]["edgeLength"], [70, 130])
        self.assertTrue(series["roam"])
        self.assertTrue(series["draggable"])

        # 5 类节点/关系分类
        cat_names = [c["name"] for c in series["categories"]]
        self.assertEqual(cat_names, ["核心企业", "投资关联", "任职关联", "疑似同电话", "疑似同地址"])

        # max_nodes=4 截断，优先保留核心节点与 1 跳节点
        self.assertLessEqual(len(series["data"]), 4)
        node_names = {n["name"] for n in series["data"]}
        self.assertIn("甲公司", node_names)
        self.assertIn("乙公司", node_names)
        self.assertIn("丙公司", node_names)

        # links 带上关系中文标签
        self.assertTrue(any(lk["value"] == "投资 60%" for lk in series["links"]))
        self.assertTrue(any(lk["value"] == "疑似同电话" for lk in series["links"]))

    def test_v112_security_and_edge_hardening(self) -> None:
        import client as ruyicha_client

        # 1. URL 日志脱敏，不泄露 RGAPI_APP_ID
        redacted = ruyicha_client._redact_url_for_log("http://10.0.0.1:8000/rgapi/gateway/secret_app_123/002001?foo=bar")
        self.assertNotIn("secret_app_123", redacted)
        self.assertEqual(redacted, "http://10.0.0.1:8000/rgapi/gateway/***/002001")

        # 2. _detect_retry_code 仅匹配状态码字段，不误匹配普通业务文本；失败响应不入缓存
        self.assertIsNone(ruyicha_client.RuyichaClient._detect_retry_code({"flag": True, "remark": "工单号622000140"}))
        self.assertEqual(
            ruyicha_client.RuyichaClient._detect_retry_code({"Service": {"Service_Header": {"service_response": {"code": "622000140"}}}}),
            "622000140",
        )
        self.assertFalse(ruyicha_client.RuyichaClient._is_cacheable_response({"flag": True, "code": "500"}))
        self.assertFalse(ruyicha_client.RuyichaClient._is_cacheable_response({"flag": True, "code": "622000140"}))
        self.assertTrue(ruyicha_client.RuyichaClient._is_cacheable_response({"flag": True, "code": "0000", "status": "存续"}))

        # 3. mask_person_name=True 时脱敏 shareholders/managers/beneficial_owners 中的自然人姓名，放行企业名
        cleaned = dlp.sanitize_output(
            {
                "shareholders": [{"name": "张三"}, {"name": "南通投资有限公司"}],
                "managers": [{"name": "欧阳明"}],
                "beneficial_owners": [{"name": "李四"}],
            },
            mask_person_name=True,
        )
        self.assertEqual(cleaned["shareholders"][0]["name"], "张*")
        self.assertEqual(cleaned["shareholders"][1]["name"], "南通投资有限公司")
        self.assertEqual(cleaned["managers"][0]["name"], "欧**")
        self.assertEqual(cleaned["beneficial_owners"][0]["name"], "李*")

        # 4. 结构化 segments 支持职务含括号而不丢边
        tdata = {
            "nodes": [
                {"id": "1", "type": "1", "innode": "true", "properties": {"name": "甲公司", "creditcode": "91320000A"}},
                {"id": "2", "type": "2", "properties": {"name": "张伟"}},
                {"id": "3", "type": "1", "properties": {"name": "乙(集团)公司", "creditcode": "91320000B"}},
            ],
            "edges": [
                {"source": "1", "target": "2", "type": "2", "properties": {"position_desc": "董事(兼总经理)"}},
                {"source": "2", "target": "3", "type": "1", "properties": {"conprop": "0.8"}},
            ],
        }
        summary = graph.build_genealogy_summary("甲公司", tdata, root_credit_code="91320000A")
        self.assertTrue(summary["enterprise_paths"][0]["segments"])
        opt = graph.build_echarts_graph_option("甲公司", summary, layer=2)
        link_vals = {lk["value"] for lk in opt["series"][0]["links"]}
        self.assertIn("任职:董事(兼总经理)", link_vals)
        self.assertIn("投资 80.0%", link_vals)


if __name__ == "__main__":
    unittest.main()
