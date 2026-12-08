# -*- coding: utf-8 -*-
"""policy-query v1.0.0 核心单元测试（unittest，同时兼容 pytest）。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

SERVICE_DIR = Path(__file__).resolve().parent.parent
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

import departments  # noqa: E402
import store  # noqa: E402


class TestPolicyQueryCore(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_env = dict(os.environ)
        os.environ["MOCK_MODE"] = "true"
        os.environ["POLICY_SOURCE_MODE"] = "auto"

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._orig_env)

    def test_manifest_ach_schema(self) -> None:
        manifest = json.loads((SERVICE_DIR / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["service_id"], "policy-query")
        self.assertEqual(manifest["version"], "1.0.0")
        self.assertEqual(manifest["entrypoint"], "server.py")
        self.assertEqual(manifest["transport"], "streamable-http")
        self.assertEqual(manifest["health_check"], "/healthz")
        self.assertIsInstance(manifest["credential_schema"], dict)
        self.assertFalse(manifest["credential_schema"]["enabled"])
        self.assertEqual(len(manifest["tools"]), 6)
        for tool in manifest["tools"]:
            self.assertEqual(tool["risk_level"], "L1")
            self.assertFalse(tool["requires_confirmation"])

    def test_department_normalization_and_dirty_enums(self) -> None:
        self.assertEqual(departments.normalize_department_name("合规管理部"), "法律合规部")
        self.assertEqual(departments.normalize_department_name("普惠金融部"), "业务管理部")
        self.assertEqual(departments.normalize_department_name("人力资源部"), "党委组织部")
        self.assertEqual(departments.normalize_department_name("科技部"), "信息科技部")
        self.assertEqual(departments.normalize_department_name("业务管理部（普惠金融部）"), "业务管理部")

        std, expanded = departments.expand_department_targets("科技部", include_generic=True)
        self.assertEqual(std, "信息科技部")
        self.assertIn("全行各部室/各支行", expanded)

        std_b, expanded_b = departments.expand_department_targets("南凌支行", include_generic=True)
        self.assertEqual(std_b, "南凌支行")
        self.assertIn("营业网点", expanded_b)
        self.assertIn("经办机构", expanded_b)

        # 脏枚举与冲突检测
        self.assertEqual(departments.normalize_responsibility_type("协办"), "配合")
        self.assertEqual(departments.normalize_responsibility_type("协助"), "配合")
        rt, conflict = departments.normalize_record_type("职责", "禁止")
        self.assertEqual(rt, "职责")
        self.assertTrue(conflict)
        self.assertEqual(departments.clean_regulation_title("皋农商银〔2024〕194号：“农机贷”业务实施细则.doc"), "“农机贷”业务实施细则")

    def test_mock_all_six_tools(self) -> None:
        repo = store.PolicyRepository()

        # 1. search_policies
        res1 = repo.search_policies(keyword="农机贷")
        self.assertTrue(res1["success"])
        self.assertEqual(res1["summary"]["total_matched_policies"], 1)

        # 2. get_policy_detail
        res2 = repo.get_policy_detail(policy_key="反宣币", record_type="禁止")
        self.assertTrue(res2["success"])
        self.assertEqual(res2["summary"]["matched_items"], 1)
        self.assertEqual(res2["rows"][0]["risk_level"], "高")

        # 3. query_department_duties (含别名归一化与共性展开)
        res3 = repo.query_department_duties(department="科技部", include_generic_subjects=True)
        self.assertTrue(res3["success"])
        self.assertEqual(res3["summary"]["normalized_department"], "信息科技部")
        self.assertEqual(res3["summary"]["total_matched"], 2)  # 1 专属 + 1 全行各部室/各支行

        # 4. query_periodic_deliverables
        res4 = repo.query_periodic_deliverables(period="quarterly", department="科技部")
        self.assertTrue(res4["success"])
        self.assertEqual(res4["summary"]["match_mode"], "text_pattern_recall")
        self.assertGreaterEqual(res4["summary"]["total_matched"], 1)

        # 5. find_duty_owner
        res5 = repo.find_duty_owner(topic="反宣币 上缴")
        self.assertTrue(res5["success"])
        self.assertGreaterEqual(res5["summary"]["total_matched_clauses"], 1)
        self.assertEqual(res5["rows"][0]["department"], "现金柜员")

        # 6. query_external_regulations
        res6 = repo.query_external_regulations(regulation_keyword="信息科技风险管理指引")
        self.assertTrue(res6["success"])
        self.assertEqual(res6["summary"]["affected_policy_count"], 1)

    def test_files_mode_reads_zip_and_skips_import_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            zpath = tmp_dir / "batch_export.zip"
            sample_raw = [
                {
                    "filename": "皋农商银〔2025〕100号：测试合规管理办法.docx",
                    "doc_no": "皋农商银〔2025〕100号",
                    "publish_date": "2025年8月1日",
                    "record_type": "职责",
                    "department": "合规管理部",
                    "duty_type": "职责",
                    "responsibility_type": "牵头",
                    "risk_level": "高",
                    "action_object": "季度合规报告",
                    "content": "每季度牵头汇总全行合规检查报告并报送高级管理层。",
                    "location": "第十条",
                    "original_text": "合规管理部每季度牵头汇总全行合规检查报告。",
                }
            ]
            sample_import = [{"履职任务": "不应重复加载", "履职部门": "法律合规部"}]
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("0001/test_raw.json", json.dumps(sample_raw, ensure_ascii=False))
                zf.writestr("0001/test_raw-import.json", json.dumps(sample_import, ensure_ascii=False))
                zf.writestr("batch-summary.json", json.dumps({"items": [{"path": "法律合规部/test.docx", "output_dir": "0001"}]}))

            os.environ["MOCK_MODE"] = "false"
            os.environ["POLICY_SOURCE_MODE"] = "files"
            os.environ["POLICY_DATA_DIR"] = str(tmp_dir)
            repo = store.PolicyRepository()

            ov = repo.overview()
            self.assertEqual(ov["active_source"], "files")
            self.assertEqual(ov["policy_count"], 1)
            self.assertEqual(ov["record_count"], 1)

            res = repo.query_department_duties(department="法律合规部", responsibility_type="牵头")
            self.assertEqual(res["summary"]["total_matched"], 1)
            self.assertEqual(res["rows"][0]["doc_no"], "皋农商银〔2025〕100号")


if __name__ == "__main__":
    unittest.main()
