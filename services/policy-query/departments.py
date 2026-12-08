# -*- coding: utf-8 -*-
"""全行标准部门归一化词表、别名展开与制度标题清洗。

词表 1:1 对齐 smart-extraction 仓库根目录 standard_departments.txt（59 组标准主体）
及 departments.csv 总行部门/分支机构映射规则。
"""
from __future__ import annotations

import re
from pathlib import Path

STANDARD_DEPARTMENTS_RAW = """
董事会
董事长
审计委员会
高级管理层
总行行长
总行副行长
支行/部门负责人
经办机构
各机构/各单位(各机构,各单位)
各条线管理部门(各条线,条线管理部门,各业务条线,业务条线)
各业务部门(业务部门,各业务部室)
全行各部室/各支行(全行各部室,总行各部室,各部门,各部室,各支行,各支行（营业部）)
员工(从业人员,全体干部员工,本行全体干部员工,全体从业人员,本行从业人员,全行从业人员,各机构从业人员)
国际业务部
业务管理部(普惠金融部)
行政办公室
党委组织部(人力资源部)
党委办公室
领导层
营业部
董事会办公室
运营管理部
安全保卫部
审计部(审计部门)
金融市场部
公司业务部
法律合规部(合规管理部)
风险管理部
党群工作部(党委宣传部)
信息科技部
信息科技部分管行长(信息科技分管行长)
数据资产部
授信调查部(授信调查部门)
纪律监督室
零售管理部
授信审批部(授信审批部门)
信贷管理部(信贷管理部门)
计划财务部(财务管理部)
工会办公室
党委
业务主管部门(主管部门,业务部门/主管部门)
各系统的管理员(系统管理员,各生产系统管理员,各系统管理员)
客户经理(经办客户经理,管户客户经理,经办机构客户经理)
审查人员
有权审批人
柜面会计人员
行为管理责任人
第一负责人(各单位第一负责人)
纪委书记
数据使用人员
数据提供部门
数据共享部门
委托数据处理部门
设备使用部门
分管数据安全的高级管理人员
业务连续性管理委员会
信息科技管理委员会
信息安全领导小组
部室/支行负责人 (直接管理的部门或机构,从业人员的直接管理人员,直接管理人员,所在部室或支行负责人,所在部门负责人,所在部门、支行负责人,机构负责人)
""".strip()

# 常用口语简称补充（如「科技部」->「信息科技部」）
EXTRA_ALIASES: dict[str, str] = {
    "科技部": "信息科技部",
    "合规部": "法律合规部",
    "风管部": "风险管理部",
    "运管部": "运营管理部",
    "金市部": "金融市场部",
    "计财部": "计划财务部",
    "安保部": "安全保卫部",
    "党办": "党委办公室",
    "董办": "董事会办公室",
    "行政办": "行政办公室",
    "办公室": "行政办公室",
    "人资部": "党委组织部",
    "人力部": "党委组织部",
    "普惠部": "业务管理部",
    "业务管理部（普惠金融部）": "业务管理部",
    "党委组织部（人力资源部）": "党委组织部",
    "党群工作部（党委宣传部）": "党群工作部",
    "网点": "营业网点",
}

HEAD_OFFICE_GENERIC_SUBJECTS: tuple[str, ...] = (
    "全行各部室/各支行",
    "各机构/各单位",
    "各业务部门",
    "各条线管理部门",
    "业务主管部门",
)

BRANCH_GENERIC_SUBJECTS: tuple[str, ...] = (
    "全行各部室/各支行",
    "各机构/各单位",
    "经办机构",
    "营业网点",
)


def _build_department_mapping() -> tuple[dict[str, str], list[str]]:
    mapping: dict[str, str] = {}
    standards: list[str] = []
    for raw_line in STANDARD_DEPARTMENTS_RAW.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = re.match(r"^([^(（]+)(?:[(（](.*)[)）])?$", line)
        if not m:
            continue
        std_name = m.group(1).strip()
        standards.append(std_name)
        mapping[std_name] = std_name
        mapping[line] = std_name
        aliases_str = m.group(2)
        if aliases_str:
            for alias in re.split(r"[,，]", aliases_str):
                a = alias.strip()
                if a:
                    mapping[a] = std_name
    for alias, std_name in EXTRA_ALIASES.items():
        mapping[alias] = std_name
    return mapping, standards


DEPARTMENT_ALIAS_MAP, STANDARD_DEPARTMENT_LIST = _build_department_mapping()


def normalize_department_name(name: str) -> str:
    """将任意部门别名/简称归一化为标准名称；未知主体保留去空白原值。"""
    cleaned = (name or "").strip()
    if not cleaned:
        return ""
    if cleaned in DEPARTMENT_ALIAS_MAP:
        return DEPARTMENT_ALIAS_MAP[cleaned]
    # 兼容中文全角括号形式，如 "业务管理部（普惠金融部）"
    no_paren = re.sub(r"[（(][^()（）]*[)）]$", "", cleaned).strip()
    if no_paren in DEPARTMENT_ALIAS_MAP:
        return DEPARTMENT_ALIAS_MAP[no_paren]
    return cleaned


def expand_department_targets(query_dept: str, *, include_generic: bool = False) -> tuple[str, set[str]]:
    """返回 (归一化标准部门名, 匹配目标集合)。

    当 include_generic=True 时，按总行部门/支行网点规则自动补充共性泛指主体。
    """
    std = normalize_department_name(query_dept)
    targets = {std}
    if not include_generic or not std:
        return std, targets
    if "支行" in std or std in ("营业部", "营业网点", "经办机构"):
        targets.update(BRANCH_GENERIC_SUBJECTS)
    elif std not in ("外规", "员工", "董事会", "董事长", "高级管理层", "总行行长", "总行副行长", "领导层"):
        targets.update(HEAD_OFFICE_GENERIC_SUBJECTS)
    return std, targets


def clean_regulation_title(filename_or_title: str) -> str:
    """对齐 exporting.py:regulation_title，从文件名提取干净制度名称。"""
    name = Path(str(filename_or_title or "").replace("\\", "/")).name
    name = re.sub(r"\.(?:docx?|pdf|json)$", "", name, flags=re.I)
    name = re.sub(r"^\d{8}_\d{6}_", "", name)
    quoted = re.search(r"《([^《》]+)》", name)
    if quoted:
        return quoted.group(1).strip()
    name = re.sub(r"^.*?[〔\[]\d{4}[〕\]]\s*\d+号\s*[:：]\s*", "", name)
    name = re.sub(
        r"(?:\s*[-_]\s*副本.*|\s*[（(](?:\d+|\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|最终版|定稿|修订稿)[）)])$",
        "",
        name,
    )
    name = re.sub(r"[_-]\d{8}(?:_\d{6})?$", "", name)
    return name.strip() or filename_or_title.strip()


def extract_doc_no_from_text(text: str) -> str:
    """从文件名/标题兜底提取文号（如 皋农商银〔2024〕194号）。"""
    m = re.search(r"[\u4e00-\u9fff]{2,12}[〔\[]\d{4}[〕\]]\s*\d+号", text or "")
    return m.group(0).replace(" ", "") if m else ""


def normalize_record_type(record_type: str, duty_type: str) -> tuple[str, bool]:
    """统一记录类型为 职责 / 禁止 / 外规，并标记是否存在 record_type != duty_type 冲突。"""
    def _norm(val: str) -> str:
        v = (val or "").strip().lower()
        if v in ("职责", "duty"):
            return "职责"
        if v in ("禁止", "prohibition"):
            return "禁止"
        if v in ("外规", "regulation", "external"):
            return "外规"
        return (val or "").strip()

    rt = _norm(record_type)
    dt = _norm(duty_type)
    conflict = bool(rt and dt and rt != dt)
    canonical = rt or dt or "职责"
    if canonical not in ("职责", "禁止", "外规"):
        # 清洗偶发模型漂移（如 权利/风险）
        canonical = "职责"
    return canonical, conflict


def normalize_responsibility_type(value: str) -> str:
    """统一责任归属为 牵头 / 配合 / 独立（兼容口头「协办」与脏值「协助」）。"""
    v = (value or "").strip()
    if not v:
        return ""
    if v in ("牵头", "主办"):
        return "牵头"
    if v in ("配合", "协办", "协助", "共同", "联合", "成员"):
        return "配合"
    if v in ("独立", "授权"):
        return "独立"
    return v


def normalize_risk_level(value: str) -> str:
    v = (value or "").strip().upper()
    if v in ("高", "H", "HIGH"):
        return "高"
    if v in ("中", "M", "MEDIUM"):
        return "中"
    if v in ("低", "L", "LOW"):
        return "低"
    return ""
