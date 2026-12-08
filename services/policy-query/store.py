# -*- coding: utf-8 -*-
"""全行制度与职责双引擎只读检索引擎（ZIP/JSON 文件直读 + 只读 DB + 高保真 MOCK_MODE）。

核心特性：
- 零门槛接入：支持直接挂载 smart-extraction 批量导出 ZIP（如 307/600+ 份包）或原始 .json 目录；
- 数据库兼容：支持直连 MySQL / GoldenDB / SQLite 只读库，自动优先读取 confirmed revision、回退 completed extraction_results；
- 诚实边界标注：周期/交付物通过原文正则召回时显式标注 match_mode="text_pattern_recall"，并提示当前数据源未维护废止状态枚举。
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
import zipfile
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    from sqlalchemy import create_engine, text
    HAS_SA = True
except ImportError:  # pragma: no cover - 离线单元测试允许无 sqlalchemy
    create_engine = text = None
    HAS_SA = False

from departments import (
    clean_regulation_title,
    expand_department_targets,
    extract_doc_no_from_text,
    normalize_department_name,
    normalize_record_type,
    normalize_responsibility_type,
    normalize_risk_level,
)

LOG = logging.getLogger("policy_query.store")


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


# ---------------------------------------------------------------- 周期与交付物正则召回字典
PERIOD_PATTERNS: dict[str, re.Pattern[str]] = {
    "monthly": re.compile(r"每月|按月|月度|逐月"),
    "quarterly": re.compile(r"每季|每季度|按季|季度"),
    "semiannual": re.compile(r"每半年|半年度|半年一次"),
    "annual": re.compile(r"每年|按年|年度|年终|年末"),
    "periodic": re.compile(r"定期|不定期|每周|按周|每日|按日|按旬"),
}

PERIOD_LABELS: dict[str, str] = {
    "monthly": "月度",
    "quarterly": "季度",
    "semiannual": "半年度",
    "annual": "年度",
    "periodic": "定期/其他周期",
}

DELIVERABLE_PATTERN = re.compile(
    r"报告|台账|登记簿|清单|方案|评估|自查|检查|排查|演练|通报|报送|汇总|总结|归档|审计|培训|复核|核对"
)

STATUS_BOUNDARY_NOTE = (
    "数据边界提示：当前源系统暂未维护结构化「生效/废止」状态流转，返回制度默认按归档有效态展示；"
    "涉及重大合规判断时请结合 OA 发文库核实最新修订/废止状态。"
)

# ---------------------------------------------------------------- 高保真脱敏样例（MOCK_MODE）
_MOCK_RAW_RECORDS: list[dict[str, Any]] = [
    {
        "filename": "皋农商银〔2024〕194号：“农机贷”业务实施细则.doc",
        "doc_no": "皋农商银〔2024〕194号",
        "publish_date": "2024年6月7日",
        "owner_dept": "信贷管理部",
        "record_type": "外规", "department": "外规", "duty_type": "外规",
        "responsibility_type": "", "risk_level": "",
        "regulation_name": "关于全省农商行与省农担公司合作开展“农机贷”业务的通知",
        "regulation_scope": "外部监管规则", "reference_type": "泛化引用", "reference_detail": "",
        "action_object": "关于全省农商行与省农担公司合作开展“农机贷”业务的通知",
        "content": "制度引用或依据《关于全省农商行与省农担公司合作开展“农机贷”业务的通知》。",
        "location": "第一条",
        "original_text": "根据江苏省农村信用社联合社、江苏省农业融资担保有限责任公司《关于全省农商行与省农担公司合作开展“农机贷”业务的通知》，制定本实施细则。",
    },
    {
        "filename": "皋农商银〔2024〕194号：“农机贷”业务实施细则.doc",
        "doc_no": "皋农商银〔2024〕194号",
        "publish_date": "2024年6月7日",
        "owner_dept": "信贷管理部",
        "record_type": "职责", "department": "业务管理部", "duty_type": "职责",
        "responsibility_type": "牵头", "risk_level": "中",
        "action_object": "农机贷业务推广",
        "content": "牵头负责“农机贷”业务推广，及时将农担公司分支机构推荐的新型农业经营主体名单推送给各支行、营业部等经办机构。",
        "location": "第三条",
        "original_text": "普惠金融部牵头负责“农机贷”业务推广，及时将农担公司分支机构推荐的新型农业经营主体名单推送给本行各支行、营业部等信贷业务经办机构。",
    },
    {
        "filename": "皋农商银〔2024〕194号：“农机贷”业务实施细则.doc",
        "doc_no": "皋农商银〔2024〕194号",
        "publish_date": "2024年6月7日",
        "owner_dept": "信贷管理部",
        "record_type": "禁止", "department": "员工", "duty_type": "禁止",
        "responsibility_type": "独立", "risk_level": "高",
        "action_object": "贷款资金流向",
        "content": "贷款资金不得进入政府平台、股市、期市或房地产等领域。",
        "location": "第五条",
        "original_text": "贷款资金不得用于国家明令禁止的投资领域和用途，不得用于个人消费，不得进入政府平台、股市、期市或房地产等领域。",
    },
    {
        "filename": "皋农商银〔2026〕153号：反宣币收缴业务管理办法及操作规程（2026年5月修订）.docx",
        "doc_no": "皋农商银〔2026〕153号",
        "publish_date": "2026年5月",
        "owner_dept": "运营管理部",
        "record_type": "禁止", "department": "营业网点", "duty_type": "禁止",
        "responsibility_type": "独立", "risk_level": "高",
        "action_object": "客户合理兑换需求",
        "content": "不得推诿、拒绝客户的合理兑换需求。",
        "location": "第二章-第六条",
        "original_text": "营业网点应畅通反宣币收兑渠道，为客户兑换反宣币提供便利，不得推诿、拒绝客户的合理兑换需求。",
    },
    {
        "filename": "皋农商银〔2026〕153号：反宣币收缴业务管理办法及操作规程（2026年5月修订）.docx",
        "doc_no": "皋农商银〔2026〕153号",
        "publish_date": "2026年5月",
        "owner_dept": "运营管理部",
        "record_type": "职责", "department": "柜面会计人员", "duty_type": "职责",
        "responsibility_type": "独立", "risk_level": "低",
        "action_object": "反宣币定期通报",
        "content": "一次性发现反宣币1张至2张，每月向运营管理部现金管理中心通报一次，遇特殊情况应及时通报。",
        "location": "第三章-第九条",
        "original_text": "（三）一次性发现反宣币1张至2张，每月向运营管理部现金管理中心通报一次，遇特殊情况应及时通报。",
    },
    {
        "filename": "皋农商银〔2026〕153号：反宣币收缴业务管理办法及操作规程（2026年5月修订）.docx",
        "doc_no": "皋农商银〔2026〕153号",
        "publish_date": "2026年5月",
        "owner_dept": "运营管理部",
        "record_type": "职责", "department": "现金柜员", "duty_type": "职责",
        "responsibility_type": "独立", "risk_level": "中",
        "action_object": "反宣币整点上缴",
        "content": "及时整点上缴反宣币，捆扎时将反宣币放在钱捆最上端并登记造册，解缴人民银行时提交交存清单。",
        "location": "第三章-第十一、十二条",
        "original_text": "综合柜员在营业终了时将兑换的反宣币交现金柜员，现金柜员及时整点上缴。解缴人民银行时，同时提交包括券别、张数等内容的交存清单。",
    },
    {
        "filename": "江苏如皋农村商业银行股份有限公司信息科技治理制度.docx",
        "doc_no": "皋农商银〔2026〕88号",
        "publish_date": "2026年3月30日",
        "owner_dept": "信息科技部",
        "record_type": "外规", "department": "外规", "duty_type": "外规",
        "responsibility_type": "", "risk_level": "",
        "regulation_name": "商业银行信息科技风险管理指引",
        "regulation_scope": "外部监管规则", "reference_type": "泛化引用", "reference_detail": "",
        "action_object": "商业银行信息科技风险管理指引",
        "content": "制度引用或依据《商业银行信息科技风险管理指引》。",
        "location": "第一章-第一条",
        "original_text": "根据《商业银行信息科技风险管理指引》等监管规定，制定本制度。",
    },
    {
        "filename": "江苏如皋农村商业银行股份有限公司信息科技治理制度.docx",
        "doc_no": "皋农商银〔2026〕88号",
        "publish_date": "2026年3月30日",
        "owner_dept": "信息科技部",
        "record_type": "职责", "department": "信息科技部", "duty_type": "职责",
        "responsibility_type": "牵头", "risk_level": "高",
        "action_object": "信息科技风险评估报告",
        "content": "每年至少开展一次全行信息科技风险全面自评估，形成年度评估报告提交信息科技管理委员会审议。",
        "location": "第三章-第十八条",
        "original_text": "信息科技部牵头每年至少开展一次全行信息科技风险全面自评估，并形成年度评估报告提交信息科技管理委员会审议。",
    },
    {
        "filename": "江苏如皋农村商业银行股份有限公司信息科技治理制度.docx",
        "doc_no": "皋农商银〔2026〕88号",
        "publish_date": "2026年3月30日",
        "owner_dept": "信息科技部",
        "record_type": "职责", "department": "全行各部室/各支行", "duty_type": "职责",
        "responsibility_type": "配合", "risk_level": "中",
        "action_object": "信息安全自查台账",
        "content": "每季度配合信息科技部开展终端安全与数据权限自查，并报送自查清单。",
        "location": "第四章-第二十五条",
        "original_text": "全行各部室、各支行每季度应配合信息科技部开展终端安全与数据权限自查，并按要求报送自查清单。",
    },
]


@dataclass
class NormalizedRecord:
    policy_id: str
    policy_title: str
    filename: str
    doc_no: str
    publish_date: str
    owner_dept: str
    record_type: str  # 职责 / 禁止 / 外规
    type_conflict: bool
    department: str
    responsibility_type: str  # 牵头 / 配合 / 独立 / ""
    risk_level: str  # 高 / 中 / 低 / ""
    regulation_name: str
    regulation_scope: str
    reference_type: str
    reference_detail: str
    action_object: str
    content: str
    location: str
    original_text: str
    review_state: str  # confirmed / completed / file_archive / mock

    def to_dict(self) -> dict[str, Any]:
        item: dict[str, Any] = {
            "policy_id": self.policy_id,
            "policy_title": self.policy_title,
            "doc_no": self.doc_no,
            "publish_date": self.publish_date,
            "owner_dept": self.owner_dept,
            "record_type": self.record_type,
            "department": self.department,
            "responsibility_type": self.responsibility_type,
            "risk_level": self.risk_level,
            "action_object": self.action_object,
            "content": self.content,
            "location": self.location,
            "original_text": self.original_text,
        }
        if self.record_type == "外规":
            item["regulation_name"] = self.regulation_name
            item["regulation_scope"] = self.regulation_scope
            item["reference_type"] = self.reference_type
            if self.reference_detail:
                item["reference_detail"] = self.reference_detail
        if self.type_conflict:
            item["type_conflict"] = True
        return item


def _make_record(raw: dict[str, Any], *, fallback_filename: str = "", fallback_owner: str = "", review_state: str = "file_archive") -> NormalizedRecord:
    filename = str(raw.get("filename") or fallback_filename or "未知制度").strip()
    policy_title = clean_regulation_title(filename)
    doc_no = str(raw.get("doc_no") or "").strip() or extract_doc_no_from_text(filename)
    publish_date = str(raw.get("publish_date") or "").strip()
    owner_dept = normalize_department_name(str(raw.get("owner_dept") or fallback_owner or ""))
    rec_type, conflict = normalize_record_type(str(raw.get("record_type") or ""), str(raw.get("duty_type") or ""))
    dept = "外规" if rec_type == "外规" else normalize_department_name(str(raw.get("department") or ""))
    resp_type = "" if rec_type == "外规" else normalize_responsibility_type(str(raw.get("responsibility_type") or ""))
    risk = "" if rec_type == "外规" else normalize_risk_level(str(raw.get("risk_level") or ""))
    policy_id = f"{doc_no}:{policy_title}" if doc_no else policy_title
    return NormalizedRecord(
        policy_id=policy_id,
        policy_title=policy_title,
        filename=filename,
        doc_no=doc_no,
        publish_date=publish_date,
        owner_dept=owner_dept,
        record_type=rec_type,
        type_conflict=conflict,
        department=dept,
        responsibility_type=resp_type,
        risk_level=risk,
        regulation_name=str(raw.get("regulation_name") or "").strip(),
        regulation_scope=str(raw.get("regulation_scope") or "").strip(),
        reference_type=str(raw.get("reference_type") or "").strip(),
        reference_detail=str(raw.get("reference_detail") or "").strip(),
        action_object=str(raw.get("action_object") or "").strip(),
        content=str(raw.get("content") or "").strip(),
        location=str(raw.get("location") or "").strip(),
        original_text=str(raw.get("original_text") or "").strip(),
        review_state=review_state,
    )


def _match_keywords(text_blob: str, keyword: str) -> bool:
    kw = (keyword or "").strip().lower()
    if not kw:
        return True
    tokens = [t for t in re.split(r"\s+", kw) if t]
    hay = text_blob.lower()
    return all(t in hay for t in tokens)


class PolicyRepository:
    """制度与职责统一只读仓库（内存倒排缓存 + 自动 TTL 刷新）。"""

    def __init__(self) -> None:
        self.mock_mode = _parse_bool(os.getenv("MOCK_MODE"), True)
        self.source_mode = (os.getenv("POLICY_SOURCE_MODE") or "auto").strip().lower()
        self.data_dir = Path((os.getenv("POLICY_DATA_DIR") or "/app/data/policy-data").strip())
        self.database_url = (os.getenv("POLICY_DATABASE_URL") or "").strip()
        self.max_rows = max(1, min(100, int(os.getenv("POLICY_MAX_ROWS") or "50")))
        self.cache_ttl = max(10, int(os.getenv("POLICY_CACHE_TTL_SECONDS") or "600"))

        self._loaded_at: float = 0.0
        self._active_source: str = "uninitialized"
        self._records: list[NormalizedRecord] = []
        self._policies: dict[str, dict[str, Any]] = {}

    def _ensure_loaded(self, force: bool = False) -> None:
        now = time.time()
        if not force and self._records and (now - self._loaded_at) < self.cache_ttl:
            return
        records: list[NormalizedRecord] = []
        source_label = "empty"

        if self.mock_mode:
            records = [_make_record(r, review_state="mock") for r in _MOCK_RAW_RECORDS]
            source_label = "mock"
        else:
            if self.source_mode in ("db", "auto") and self.database_url:
                db_records = self._load_from_db()
                if db_records:
                    records = db_records
                    source_label = "database"
            if not records and self.source_mode in ("files", "auto"):
                file_records = self._load_from_files(self.data_dir)
                if file_records:
                    records = file_records
                    source_label = "files"

        self._records = records
        self._policies = self._build_policy_index(records)
        self._active_source = source_label
        self._loaded_at = now
        LOG.info("PolicyRepository loaded source=%s policies=%d records=%d", source_label, len(self._policies), len(records))

    def _load_from_db(self) -> list[NormalizedRecord]:
        if not HAS_SA or not self.database_url:
            return []
        try:
            engine = create_engine(self.database_url, pool_pre_ping=True)
            out: list[NormalizedRecord] = []
            with engine.connect() as conn:
                tasks = conn.execute(text("""
                    SELECT t.id, t.filename, t.source_path, t.status,
                           d.title AS doc_title, d.doc_no AS doc_no,
                           v.publish_date AS publish_date,
                           o.name AS owner_dept
                    FROM extraction_tasks t
                    LEFT JOIN regulation_versions v ON t.regulation_version_id = v.id
                    LEFT JOIN regulation_documents d ON v.document_id = d.id
                    LEFT JOIN org_units o ON d.org_id = o.id
                    WHERE t.status IN ('confirmed', 'completed')
                    ORDER BY CASE WHEN t.status = 'confirmed' THEN 0 ELSE 1 END, t.updated_at DESC
                """)).mappings().all()

                seen_keys: set[str] = set()
                for t in tasks:
                    fname = str(t.get("filename") or t.get("doc_title") or "")
                    dedupe_key = clean_regulation_title(fname)
                    if dedupe_key in seen_keys:
                        continue
                    seen_keys.add(dedupe_key)
                    owner = str(t.get("owner_dept") or "")
                    if not owner and t.get("source_path"):
                        parts = str(t["source_path"]).replace("\\", "/").split("/")
                        if len(parts) >= 2:
                            owner = parts[-2]

                    rev = conn.execute(text("""
                        SELECT results_json FROM extraction_result_revisions
                        WHERE task_id = :tid AND status = 'confirmed'
                        ORDER BY revision_no DESC LIMIT 1
                    """), {"tid": t["id"]}).mappings().first()

                    raw_list: list[dict[str, Any]] = []
                    state = "completed"
                    if rev and rev.get("results_json"):
                        parsed = json.loads(rev["results_json"]) if isinstance(rev["results_json"], str) else rev["results_json"]
                        if isinstance(parsed, list):
                            raw_list = parsed
                            state = "confirmed"
                    if not raw_list:
                        rows = conn.execute(text("""
                            SELECT record_json FROM extraction_results
                            WHERE task_id = :tid AND is_deleted = 0
                            ORDER BY sequence ASC
                        """), {"tid": t["id"]}).mappings().all()
                        for r in rows:
                            rj = r.get("record_json")
                            obj = json.loads(rj) if isinstance(rj, str) else rj
                            if isinstance(obj, dict):
                                raw_list.append(obj)

                    for raw in raw_list:
                        if not isinstance(raw, dict):
                            continue
                        enriched = dict(raw)
                        if not enriched.get("doc_no") and t.get("doc_no"):
                            enriched["doc_no"] = t["doc_no"]
                        if not enriched.get("publish_date") and t.get("publish_date"):
                            enriched["publish_date"] = t["publish_date"]
                        out.append(_make_record(enriched, fallback_filename=fname, fallback_owner=owner, review_state=state))
            return out
        except Exception as exc:
            LOG.warning("Failed to load policies from DB: %s", exc.__class__.__name__)
            return []

    def _load_from_files(self, directory: Path) -> list[NormalizedRecord]:
        if not directory.exists() or not directory.is_dir():
            return []
        out: list[NormalizedRecord] = []
        seen_policies: set[str] = set()

        def _ingest_json_bytes(raw_bytes: bytes, source_name: str, owner_hint: str) -> None:
            try:
                data = json.loads(raw_bytes.decode("utf-8"))
            except Exception:
                return
            if not isinstance(data, list) or not data or not isinstance(data[0], dict):
                return
            # 跳过 -import.json 导出模板（仅含中文字段）
            if "履职任务" in data[0] and "record_type" not in data[0]:
                return
            first_fname = str(data[0].get("filename") or source_name)
            pkey = clean_regulation_title(first_fname)
            if pkey in seen_policies:
                return
            seen_policies.add(pkey)
            for item in data:
                if isinstance(item, dict):
                    out.append(_make_record(item, fallback_filename=source_name, fallback_owner=owner_hint, review_state="file_archive"))

        # 1. 扫描 ZIP 归档包（如 共 307 份 · 完成 292 · 失败 15.zip）
        for zpath in sorted(directory.rglob("*.zip")):
            try:
                with zipfile.ZipFile(zpath, "r") as zf:
                    # 尝试读取 batch-summary.json 还原归属部门
                    owner_by_dir: dict[str, str] = {}
                    for info in zf.infolist():
                        if info.filename.endswith("batch-summary.json"):
                            try:
                                summary = json.loads(zf.read(info).decode("utf-8"))
                                for it in summary.get("items") or []:
                                    p = str(it.get("path") or "").replace("\\", "/")
                                    if "/" in p and it.get("output_dir"):
                                        owner_by_dir[str(it["output_dir"]).strip("/")] = p.split("/")[0]
                            except Exception:
                                pass
                    for info in zf.infolist():
                        fname = info.filename
                        if info.is_dir() or not fname.lower().endswith(".json"):
                            continue
                        base = Path(fname).name
                        if base.endswith("-import.json") or base in ("batch-summary.json", "manifest.json"):
                            continue
                        parent_dir = Path(fname).parent.name
                        owner_hint = owner_by_dir.get(parent_dir, "")
                        _ingest_json_bytes(zf.read(info), base, owner_hint)
            except Exception as exc:
                LOG.warning("Failed to read zip %s: %s", zpath.name, exc.__class__.__name__)

        # 2. 扫描独立原始 .json 文件
        for jpath in sorted(directory.rglob("*.json")):
            base = jpath.name
            if base.endswith("-import.json") or base in ("batch-summary.json", "manifest.json"):
                continue
            owner_hint = jpath.parent.name if jpath.parent != directory else ""
            try:
                _ingest_json_bytes(jpath.read_bytes(), base, owner_hint)
            except Exception:
                continue

        return out

    @staticmethod
    def _build_policy_index(records: list[NormalizedRecord]) -> dict[str, dict[str, Any]]:
        policies: dict[str, dict[str, Any]] = {}
        for rec in records:
            p = policies.get(rec.policy_id)
            if not p:
                p = {
                    "policy_id": rec.policy_id,
                    "policy_title": rec.policy_title,
                    "filename": rec.filename,
                    "doc_no": rec.doc_no,
                    "publish_date": rec.publish_date,
                    "owner_dept": rec.owner_dept,
                    "review_state": rec.review_state,
                    "duty_count": 0,
                    "prohibition_count": 0,
                    "regulation_count": 0,
                    "high_risk_count": 0,
                    "departments": Counter(),
                }
                policies[rec.policy_id] = p
            if not p["doc_no"] and rec.doc_no:
                p["doc_no"] = rec.doc_no
            if not p["publish_date"] and rec.publish_date:
                p["publish_date"] = rec.publish_date
            if not p["owner_dept"] and rec.owner_dept:
                p["owner_dept"] = rec.owner_dept
            if rec.record_type == "职责":
                p["duty_count"] += 1
            elif rec.record_type == "禁止":
                p["prohibition_count"] += 1
            elif rec.record_type == "外规":
                p["regulation_count"] += 1
            if rec.risk_level == "高":
                p["high_risk_count"] += 1
            if rec.department and rec.department != "外规":
                p["departments"][rec.department] += 1
        return policies

    def overview(self) -> dict[str, Any]:
        self._ensure_loaded()
        type_counts = Counter(r.record_type for r in self._records)
        top_depts = Counter(r.department for r in self._records if r.department and r.department != "外规").most_common(12)
        return {
            "active_source": self._active_source,
            "policy_count": len(self._policies),
            "record_count": len(self._records),
            "by_record_type": dict(type_counts),
            "top_departments": [{"department": d, "count": c} for d, c in top_depts],
            "status_note": STATUS_BOUNDARY_NOTE,
        }

    # ---------------------------------------------------------------- Tool 1: 检索制度清单
    def search_policies(
        self,
        *,
        keyword: str = "",
        doc_no: str = "",
        department: str = "",
        limit: int = 20,
        offset: int = 0,
    ) -> dict[str, Any]:
        self._ensure_loaded()
        safe_limit = max(1, min(self.max_rows, int(limit)))
        safe_offset = max(0, int(offset))
        norm_dept = normalize_department_name(department) if department else ""
        clean_doc_no = (doc_no or "").strip().lower()

        matched = []
        for p in self._policies.values():
            if clean_doc_no and clean_doc_no not in (p["doc_no"] or "").lower() and clean_doc_no not in p["filename"].lower():
                continue
            if norm_dept:
                if p["owner_dept"] != norm_dept and norm_dept not in p["departments"]:
                    continue
            blob = f"{p['policy_title']} {p['doc_no']} {p['owner_dept']} {' '.join(p['departments'].keys())}"
            if not _match_keywords(blob, keyword):
                continue
            matched.append({
                "policy_id": p["policy_id"],
                "policy_title": p["policy_title"],
                "doc_no": p["doc_no"],
                "publish_date": p["publish_date"],
                "owner_dept": p["owner_dept"],
                "duty_count": p["duty_count"],
                "prohibition_count": p["prohibition_count"],
                "regulation_count": p["regulation_count"],
                "high_risk_count": p["high_risk_count"],
                "top_departments": [d for d, _ in p["departments"].most_common(5)],
            })

        matched.sort(key=lambda x: (-(x["duty_count"] + x["prohibition_count"]), x["policy_title"]))
        paged = matched[safe_offset:safe_offset + safe_limit]
        return {
            "success": True,
            "source": self._active_source,
            "warnings": [STATUS_BOUNDARY_NOTE],
            "summary": {
                "total_matched_policies": len(matched),
                "returned": len(paged),
                "offset": safe_offset,
                "limit": safe_limit,
                "normalized_department": norm_dept or None,
            },
            "rows": paged,
        }

    # ---------------------------------------------------------------- Tool 2: 查看单份制度详情
    def get_policy_detail(
        self,
        *,
        policy_key: str,
        record_type: str = "",
        risk_level: str = "",
        department: str = "",
        limit: int = 40,
        offset: int = 0,
    ) -> dict[str, Any]:
        self._ensure_loaded()
        key_clean = (policy_key or "").strip()
        if not key_clean:
            raise ValueError("policy_key（制度名称、文号或 policy_id）不能为空")

        # 精确或模糊定位唯一制度
        target_id = None
        if key_clean in self._policies:
            target_id = key_clean
        else:
            candidates = [
                pid for pid, p in self._policies.items()
                if key_clean.lower() in pid.lower()
                or key_clean.lower() in p["policy_title"].lower()
                or (p["doc_no"] and key_clean.lower() in p["doc_no"].lower())
            ]
            if not candidates:
                return {"success": False, "source": self._active_source, "error": f"未找到匹配制度: {key_clean}"}
            target_id = candidates[0]

        p_meta = self._policies[target_id]
        norm_type = normalize_record_type(record_type, "")[0] if record_type.strip() else ""
        norm_risk = normalize_risk_level(risk_level) if risk_level.strip() else ""
        norm_dept = normalize_department_name(department) if department.strip() else ""

        items = [r for r in self._records if r.policy_id == target_id]
        if norm_type:
            items = [r for r in items if r.record_type == norm_type]
        if norm_risk:
            items = [r for r in items if r.risk_level == norm_risk]
        if norm_dept:
            items = [r for r in items if r.department == norm_dept]

        safe_limit = max(1, min(self.max_rows, int(limit)))
        safe_offset = max(0, int(offset))
        paged = [r.to_dict() for r in items[safe_offset:safe_offset + safe_limit]]
        return {
            "success": True,
            "source": self._active_source,
            "warnings": [STATUS_BOUNDARY_NOTE],
            "summary": {
                "policy_id": p_meta["policy_id"],
                "policy_title": p_meta["policy_title"],
                "doc_no": p_meta["doc_no"],
                "publish_date": p_meta["publish_date"],
                "owner_dept": p_meta["owner_dept"],
                "duty_count": p_meta["duty_count"],
                "prohibition_count": p_meta["prohibition_count"],
                "regulation_count": p_meta["regulation_count"],
                "departments": dict(p_meta["departments"].most_common(15)),
                "matched_items": len(items),
                "returned": len(paged),
                "offset": safe_offset,
                "limit": safe_limit,
            },
            "rows": paged,
        }

    # ---------------------------------------------------------------- Tool 3: 按部门查职责与红线
    def query_department_duties(
        self,
        *,
        department: str,
        record_type: str = "",
        responsibility_type: str = "",
        risk_level: str = "",
        keyword: str = "",
        include_generic_subjects: bool = False,
        limit: int = 40,
        offset: int = 0,
    ) -> dict[str, Any]:
        self._ensure_loaded()
        if not (department or "").strip():
            raise ValueError("department（部门名称）不能为空")

        std_dept, targets = expand_department_targets(department, include_generic=include_generic_subjects)
        norm_type = normalize_record_type(record_type, "")[0] if record_type.strip() else ""
        norm_resp = normalize_responsibility_type(responsibility_type) if responsibility_type.strip() else ""
        norm_risk = normalize_risk_level(risk_level) if risk_level.strip() else ""

        matched = []
        for r in self._records:
            if r.record_type == "外规":
                continue
            if r.department not in targets:
                continue
            if norm_type and r.record_type != norm_type:
                continue
            if norm_resp and r.responsibility_type != norm_resp:
                continue
            if norm_risk and r.risk_level != norm_risk:
                continue
            blob = f"{r.policy_title} {r.action_object} {r.content} {r.original_text}"
            if not _match_keywords(blob, keyword):
                continue
            matched.append(r)

        # 高风险与牵头优先排序
        risk_rank = {"高": 0, "中": 1, "低": 2, "": 3}
        resp_rank = {"牵头": 0, "独立": 1, "配合": 2, "": 3}
        matched.sort(key=lambda r: (risk_rank.get(r.risk_level, 3), resp_rank.get(r.responsibility_type, 3), r.policy_title))

        safe_limit = max(1, min(self.max_rows, int(limit)))
        safe_offset = max(0, int(offset))
        paged = [r.to_dict() for r in matched[safe_offset:safe_offset + safe_limit]]
        return {
            "success": True,
            "source": self._active_source,
            "warnings": [STATUS_BOUNDARY_NOTE],
            "summary": {
                "input_department": department.strip(),
                "normalized_department": std_dept,
                "matched_subjects": sorted(targets),
                "include_generic_subjects": include_generic_subjects,
                "total_matched": len(matched),
                "by_record_type": dict(Counter(r.record_type for r in matched)),
                "by_responsibility_type": dict(Counter(r.responsibility_type for r in matched if r.responsibility_type)),
                "by_risk_level": dict(Counter(r.risk_level for r in matched if r.risk_level)),
                "covered_policies": len({r.policy_id for r in matched}),
                "returned": len(paged),
                "offset": safe_offset,
                "limit": safe_limit,
            },
            "rows": paged,
        }

    # ---------------------------------------------------------------- Tool 4: 定期动作与交付物督办
    def query_periodic_deliverables(
        self,
        *,
        period: str = "all",
        department: str = "",
        keyword: str = "",
        include_generic_subjects: bool = True,
        limit: int = 40,
        offset: int = 0,
    ) -> dict[str, Any]:
        self._ensure_loaded()
        period_l = (period or "all").strip().lower()
        alias_period = {"月": "monthly", "月度": "monthly", "季": "quarterly", "季度": "quarterly", "半年": "semiannual", "半年度": "semiannual", "年": "annual", "年度": "annual", "定期": "periodic", "全部": "all"}
        period_key = alias_period.get(period_l, period_l)
        if period_key != "all" and period_key not in PERIOD_PATTERNS:
            raise ValueError(f"不支持的 period={period!r}，允许值: all / monthly / quarterly / semiannual / annual / periodic")

        std_dept, targets = ("", set())
        if (department or "").strip():
            std_dept, targets = expand_department_targets(department, include_generic=include_generic_subjects)

        matched: list[dict[str, Any]] = []
        for r in self._records:
            if r.record_type != "职责":
                continue
            if targets and r.department not in targets:
                continue
            blob = f"{r.action_object} {r.content} {r.original_text}"
            if not _match_keywords(blob, keyword):
                continue

            hit_periods = [PERIOD_LABELS[k] for k, pat in PERIOD_PATTERNS.items() if pat.search(blob)]
            if period_key == "all":
                if not hit_periods:
                    continue
            else:
                if not PERIOD_PATTERNS[period_key].search(blob):
                    continue
            deliverables = sorted(set(DELIVERABLE_PATTERN.findall(blob)))
            item = r.to_dict()
            item["matched_periods"] = hit_periods
            item["matched_deliverables"] = deliverables
            matched.append(item)

        safe_limit = max(1, min(self.max_rows, int(limit)))
        safe_offset = max(0, int(offset))
        paged = matched[safe_offset:safe_offset + safe_limit]
        return {
            "success": True,
            "source": self._active_source,
            "warnings": [
                "周期与交付物为基于制度条款原文的正则召回（match_mode=text_pattern_recall），建议结合原文核对精确截止日。",
                STATUS_BOUNDARY_NOTE,
            ],
            "summary": {
                "match_mode": "text_pattern_recall",
                "period": period_key,
                "normalized_department": std_dept or None,
                "total_matched": len(matched),
                "by_department_top10": dict(Counter(x["department"] for x in matched).most_common(10)),
                "returned": len(paged),
                "offset": safe_offset,
                "limit": safe_limit,
            },
            "rows": paged,
        }

    # ---------------------------------------------------------------- Tool 5: 跨部门定责溯源
    def find_duty_owner(self, *, topic: str, limit: int = 30) -> dict[str, Any]:
        self._ensure_loaded()
        clean_topic = (topic or "").strip()
        if not clean_topic:
            raise ValueError("topic（业务/合规事项关键词）不能为空")
        safe_limit = max(1, min(self.max_rows, int(limit)))

        matched: list[NormalizedRecord] = []
        for r in self._records:
            if r.record_type == "外规":
                continue
            blob = f"{r.policy_title} {r.action_object} {r.content} {r.original_text}"
            if _match_keywords(blob, clean_topic):
                matched.append(r)

        lead_depts = Counter(r.department for r in matched if r.responsibility_type == "牵头")
        coop_depts = Counter(r.department for r in matched if r.responsibility_type == "配合")
        indep_depts = Counter(r.department for r in matched if r.responsibility_type == "独立")
        prohib_depts = Counter(r.department for r in matched if r.record_type == "禁止")

        # 牵头优先展示
        resp_rank = {"牵头": 0, "配合": 1, "独立": 2, "": 3}
        matched.sort(key=lambda r: (resp_rank.get(r.responsibility_type, 3), 0 if r.risk_level == "高" else 1, r.policy_title))
        return {
            "success": True,
            "source": self._active_source,
            "warnings": [STATUS_BOUNDARY_NOTE],
            "summary": {
                "topic": clean_topic,
                "total_matched_clauses": len(matched),
                "lead_departments": [{"department": d, "clauses": c} for d, c in lead_depts.most_common(10)],
                "cooperating_departments": [{"department": d, "clauses": c} for d, c in coop_depts.most_common(10)],
                "independent_subjects": [{"department": d, "clauses": c} for d, c in indep_depts.most_common(10)],
                "prohibition_subjects": [{"department": d, "clauses": c} for d, c in prohib_depts.most_common(10)],
                "returned": min(len(matched), safe_limit),
            },
            "rows": [r.to_dict() for r in matched[:safe_limit]],
        }

    # ---------------------------------------------------------------- Tool 6: 外规影响面评估
    def query_external_regulations(
        self,
        *,
        regulation_keyword: str = "",
        regulation_scope: str = "",
        limit: int = 40,
        offset: int = 0,
    ) -> dict[str, Any]:
        self._ensure_loaded()
        scope_clean = (regulation_scope or "").strip()
        matched: list[NormalizedRecord] = []
        for r in self._records:
            if r.record_type != "外规":
                continue
            if scope_clean and r.regulation_scope != scope_clean:
                continue
            blob = f"{r.regulation_name} {r.content} {r.original_text} {r.policy_title}"
            if not _match_keywords(blob, regulation_keyword):
                continue
            matched.append(r)

        affected_policies = sorted({f"{r.doc_no} {r.policy_title}".strip() for r in matched})
        safe_limit = max(1, min(self.max_rows, int(limit)))
        safe_offset = max(0, int(offset))
        paged = [r.to_dict() for r in matched[safe_offset:safe_offset + safe_limit]]
        return {
            "success": True,
            "source": self._active_source,
            "warnings": [STATUS_BOUNDARY_NOTE],
            "summary": {
                "regulation_keyword": regulation_keyword.strip() or None,
                "regulation_scope": scope_clean or None,
                "total_references": len(matched),
                "affected_policy_count": len(affected_policies),
                "affected_policies_sample": affected_policies[:20],
                "by_scope": dict(Counter(r.regulation_scope for r in matched if r.regulation_scope)),
                "by_reference_type": dict(Counter(r.reference_type for r in matched if r.reference_type)),
                "returned": len(paged),
                "offset": safe_offset,
                "limit": safe_limit,
            },
            "rows": paged,
        }
