# -*- coding: utf-8 -*-
"""银行间现券成交单解析、对手方规范化、29 列 TICM 导入模板生成与防重台账引擎。"""

from __future__ import annotations

import base64
import csv
import io
import json
import logging
import math
import os
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import openpyxl

from ticm_live import (
    TICMError,
    has_personal_ticm_credentials,
    resolve_ticm_credentials,
)

LOG = logging.getLogger("ticm_query.bond_import")

SERVICE_DIR = Path(__file__).resolve().parent
DEFAULT_MAPPING_CSV = SERVICE_DIR / "data" / "counterparty_mapping.csv"
DEFAULT_LEDGER_DB = SERVICE_DIR / "data" / "bond_import_ledger.db"
CONTAINER_DATA_DIR = Path("/app/data")


def resolve_default_ledger_db(
    container_data_dir: Path = CONTAINER_DATA_DIR,
    fallback_db: Path = DEFAULT_LEDGER_DB,
) -> Path:
    """容器内 /app/data 存在且可写时默认将台账落入持久化目录，否则回退到本地 SERVICE_DIR/data。"""
    if container_data_dir.is_dir() and os.access(container_data_dir, os.W_OK):
        return container_data_dir / "ticm_bond_import_ledger.db"
    return fallback_db
DEFAULT_SELL_PORTFOLIO = "320622900-BOND-江苏如皋农村商业银行股份有限公司-债券投资"
CONFIRM_TOKEN_TTL_SECONDS = 600.0

EXPORT_COLUMNS_29: tuple[str, ...] = (
    "序号",
    "成交编号",
    "交易场所*",
    "债券代码*",
    "交易类型*",
    "交易方向*",
    "对手方*",
    "是否区间审批*",
    "券面总额（万元）",
    "券面下限（万元）",
    "券面上限（万元）",
    "交易日期*",
    "清算速度*",
    "清算类型*",
    "净价（元/百元面值）",
    "净价下限（元/百元面值）",
    "净价上限（元/百元面值）",
    "结算方式*",
    "申请事由*",
    "投资组合*",
    "指定为FVTPL",
    "业务模式",
    "指定原因",
    "金融资产分类",
    "卖空券面（万元）",
    "费用金额（元）",
    "本方",
    "本方交易员",
    "对手方交易员",
)


def _utc_now_z() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_brackets_and_spaces(text: str) -> str:
    """强制将中文全角括号 '（）' 规范化为英文半角括号 '()' 并去除多余空白。"""
    cleaned = (text or "").replace("（", "(").replace("）", ")").strip()
    return re.sub(r"\s+", " ", cleaned)


def load_counterparty_registry() -> tuple[dict[str, str], set[str]]:
    """加载内置 175 条简称映射与可选外部 TICM_COUNTERPARTY_MAP_PATH 准入全称库。"""
    short_map: dict[str, str] = {}
    admitted_full_names: set[str] = set()

    def _ingest_csv(path: Path) -> None:
        if not path.is_file():
            return
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.reader(fh)
            for idx, row in enumerate(reader):
                if not row:
                    continue
                cols = [normalize_brackets_and_spaces(c) for c in row]
                if idx == 0 and cols[0] in {"short_name", "简称", "全称", "full_name"}:
                    continue
                if len(cols) >= 2 and cols[0] and cols[1]:
                    short_map[cols[0]] = cols[1]
                    admitted_full_names.add(cols[1])
                elif len(cols) == 1 and cols[0]:
                    admitted_full_names.add(cols[0])

    _ingest_csv(DEFAULT_MAPPING_CSV)
    extra_raw = (os.getenv("TICM_COUNTERPARTY_MAP_PATH") or "").strip()
    if extra_raw:
        for part in extra_raw.split(","):
            p = part.strip()
            if p:
                _ingest_csv(Path(p))
    return short_map, admitted_full_names


def resolve_counterparty(
    raw_cp: str,
    short_map: dict[str, str],
    admitted_full_names: set[str],
) -> tuple[str | None, str]:
    """
    按「内置/外部精确简称映射 -> 准入全称精确匹配 -> 唯一安全匹配 -> 原文透传（非强制拦截）」解析对手方。
    仅对手方为空时拦截；未命中映射表时按清洗后的原文透传，并返回复核提示。
    """
    clean = normalize_brackets_and_spaces(raw_cp)
    if not clean:
        return None, "对手方为空"
    if clean in short_map:
        return normalize_brackets_and_spaces(short_map[clean]), ""
    if clean in admitted_full_names:
        return clean, ""

    # 唯一安全匹配（仅当恰好命中唯一一个准入全称时采纳；二义不猜）
    candidates = [full for full in admitted_full_names if clean in full]
    if len(candidates) == 1:
        return candidates[0], ""
    return clean, f"[复核] 未命中内置对手方映射，已按原文「{clean}」透传，请确认与 TICM 标准名称一致"


def _parse_trade_date(raw_val: Any, seq: int) -> datetime:
    if isinstance(raw_val, datetime):
        return raw_val.replace(hour=0, minute=0, second=0, microsecond=0)
    text = str(raw_val or "").strip()
    if not text:
        raise ValueError(f"第{seq}笔成交缺少字段：成交时间")
    normalized = text.replace("/", "-").replace("年", "-").replace("月", "-").replace("日", "")
    # 支持 "2026-12-09 10:20:30" 或 "2026-12-09"
    date_part = normalized.split()[0]
    try:
        dt = datetime.fromisoformat(date_part)
        return dt.replace(hour=0, minute=0, second=0, microsecond=0)
    except ValueError as exc:
        raise ValueError(f"第{seq}笔成交时间格式错误: {text}") from exc


def _parse_positive_float(raw_val: Any, field_label: str, seq: int) -> float:
    text = str(raw_val or "").replace(",", "").strip()
    try:
        val = float(text)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"第{seq}笔{field_label}必须是有效正数") from exc
    if not (0 < val < math.inf):
        raise ValueError(f"第{seq}笔{field_label}必须是有效正数")
    return val


OVERRIDE_COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "交易场所*": ("交易场所*", "交易场所", "market"),
    "交易类型*": ("交易类型*", "交易类型", "trade_type"),
    "是否区间审批*": ("是否区间审批*", "是否区间审批", "range_approval"),
    "券面下限（万元）": ("券面下限（万元）", "券面下限(万元)", "券面下限"),
    "券面上限（万元）": ("券面上限（万元）", "券面上限(万元)", "券面上限"),
    "清算类型*": ("清算类型*", "清算类型", "settle_type"),
    "净价下限（元/百元面值）": ("净价下限（元/百元面值）", "净价下限"),
    "净价上限（元/百元面值）": ("净价上限（元/百元面值）", "净价上限"),
    "结算方式*": ("结算方式*", "结算方式", "settle_method"),
    "申请事由*": ("申请事由*", "申请事由", "reason"),
    "投资组合*": ("投资组合*", "投资组合", "投组", "投资组别", "投资账户", "组合", "portfolio"),
    "指定为FVTPL": ("指定为FVTPL", "FVTPL", "fvtpl"),
    "业务模式": ("业务模式", "business_model"),
    "指定原因": ("指定原因", "fvtpl_reason"),
    "金融资产分类": ("金融资产分类", "资产分类", "account_class", "asset_class"),
    "卖空券面（万元）": ("卖空券面（万元）", "卖空券面(万元)", "卖空券面"),
    "费用金额（元）": ("费用金额（元）", "费用金额(元)", "费用金额", "fee"),
}


def _normalize_structured_deal(raw: dict[str, Any]) -> dict[str, Any]:
    """统一结构化字段别名（兼容中文列名与英文键名），并保留所有可选覆盖字段供用户二次确认调整。"""
    normalized: dict[str, Any] = {
        "成交编号": str(raw.get("成交编号") or raw.get("deal_id") or "").strip(),
        "成交时间": raw.get("成交时间") or raw.get("trade_date") or raw.get("deal_date") or "",
        "代码": str(raw.get("代码") or raw.get("bond_code") or "").strip(),
        "本方方向": str(raw.get("本方方向") or raw.get("direction") or "").strip(),
        "本方交易员": str(raw.get("本方交易员") or raw.get("trader") or "").strip(),
        "对手方": str(raw.get("对手方") or raw.get("counterparty") or "").strip(),
        "净价": raw.get("净价") if raw.get("净价") not in (None, "") else raw.get("net_price"),
        "券面总额(万)": (
            raw.get("券面总额(万)")
            if raw.get("券面总额(万)") not in (None, "")
            else raw.get("amount_wan")
        ),
        "清算速度": str(raw.get("清算速度") or raw.get("settle_speed") or "").strip(),
        "本方": str(raw.get("本方") or raw.get("our_party") or "").strip(),
        "对手方交易员": str(raw.get("对手方交易员") or raw.get("cp_trader") or "").strip(),
    }
    overrides: dict[str, Any] = {}
    for col_name, aliases in OVERRIDE_COLUMN_ALIASES.items():
        for key in aliases:
            if key in raw and raw[key] is not None:
                val = raw[key]
                overrides[col_name] = val.strip() if isinstance(val, str) else val
                break
    if overrides:
        normalized["_overrides"] = overrides
    return normalized


def _parse_text_deal(text: str, source_name: str = "text") -> dict[str, Any]:
    """从 CFETS 现券成交单纯文本（PDF 提取或人工粘贴）解析标准字段。"""
    src = (text or "").strip()
    if not src:
        raise ValueError(f"{source_name} 内容为空")

    def _find(patterns: list[str]) -> str:
        for pat in patterns:
            m = re.search(pat, src, re.IGNORECASE | re.MULTILINE)
            if m:
                return m.group(1).strip()
        return ""

    deal_id = _find([
        r"成交编号\s*[:：]?\s*([A-Za-z0-9_-]{6,})",
        r"CBT\d{8,}[A-Za-z0-9_-]*",
    ])
    if not deal_id:
        m_cbt = re.search(r"(CBT\d{8,}[A-Za-z0-9_-]*)", src)
        if m_cbt:
            deal_id = m_cbt.group(1).strip()

    deal_date = _find([
        r"成交日期\s*[:：]?\s*(\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?)",
        r"成交时间\s*[:：]?\s*(\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?)",
    ])
    settle_date = _find([
        r"结算日(?:期)?\s*[:：]?\s*(\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?)",
    ])
    speed = _find([r"清算速度\s*[:：]?\s*(T\+[01])"])
    if not speed:
        if deal_date and settle_date:
            d1 = _parse_trade_date(deal_date, 1)
            d2 = _parse_trade_date(settle_date, 1)
            speed = "T+0" if d1 == d2 else "T+1"
        else:
            speed = "T+1"

    direction = _find([r"(?:本方方向|交易方向)\s*[:：]?\s*(买入|卖出)"])
    bond_code = _find([r"(?:债券代码|代码)\s*[:：]?\s*([A-Za-z0-9.]{4,20})"])
    net_price = _find([r"净价(?:（元/百元面值）|\(元\))?\s*[:：]?\s*([0-9]+(?:\.[0-9]+)?)"] )
    amount_wan = _find([r"券面总额\s*(?:（万元）|\(万(?:元)?\))?\s*[:：]?\s*([0-9,]+(?:\.[0-9]+)?)"] )
    counterparty = _find([r"对手方\s*[:：]?\s*([^\r\n]+)"])
    our_party = _find([r"本方\s*[:：]?\s*([^\r\n]+)"])
    trader = _find([r"本方交易员\s*[:：]?\s*([^\r\n]+)"])
    cp_trader = _find([r"对手方交易员\s*[:：]?\s*([^\r\n]+)"])

    return {
        "成交编号": deal_id,
        "成交时间": deal_date,
        "代码": bond_code,
        "本方方向": direction,
        "本方交易员": trader,
        "对手方": counterparty,
        "净价": net_price,
        "券面总额(万)": amount_wan,
        "清算速度": speed,
        "本方": our_party,
        "对手方交易员": cp_trader,
    }


def _parse_xlsx_base64(xlsx_b64: str) -> list[dict[str, Any]]:
    raw_bytes = base64.b64decode(xlsx_b64.strip())
    wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), data_only=True)
    ws = wb.active
    rows_iter = list(ws.iter_rows(values_only=True))
    if not rows_iter:
        return []
    headers = [str(h or "").strip() for h in rows_iter[0]]
    deals: list[dict[str, Any]] = []
    for row in rows_iter[1:]:
        if not any(v is not None and str(v).strip() != "" for v in row):
            continue
        item = {headers[i]: ("" if row[i] is None else row[i]) for i in range(min(len(headers), len(row)))}
        deals.append(_normalize_structured_deal(item))
    return deals


def _extract_pdf_text(pdf_bytes: bytes) -> str:
    try:
        import pdfplumber
    except ImportError as exc:
        raise RuntimeError("缺少 pdfplumber 依赖，无法解析 PDF 成交单") from exc
    parts: list[str] = []
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            txt = page.extract_text() or ""
            if txt.strip():
                parts.append(txt)
    return "\n".join(parts)


def parse_deals_input(
    *,
    xlsx_base64: str = "",
    pdf_files: list[dict[str, Any]] | None = None,
    raw_texts: list[str] | str | None = None,
    deals: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """统一解析 4 种输入形态（xlsx_base64 / pdf_files / raw_texts / deals）。"""
    parsed: list[dict[str, Any]] = []
    if xlsx_base64 and xlsx_base64.strip():
        parsed.extend(_parse_xlsx_base64(xlsx_base64))
    if pdf_files:
        for idx, pf in enumerate(pdf_files, start=1):
            fname = str(pf.get("filename") or f"pdf_{idx}")
            b64 = str(pf.get("content_base64") or "").strip()
            if not b64:
                continue
            txt = _extract_pdf_text(base64.b64decode(b64))
            parsed.append(_parse_text_deal(txt, source_name=fname))
    if raw_texts:
        text_list = [raw_texts] if isinstance(raw_texts, str) else list(raw_texts)
        for idx, txt in enumerate(text_list, start=1):
            if str(txt or "").strip():
                parsed.append(_parse_text_deal(str(txt), source_name=f"raw_text_{idx}"))
    if deals:
        for item in deals:
            if isinstance(item, dict):
                parsed.append(_normalize_structured_deal(item))
    return parsed


def convert_to_29col_row(
    item: dict[str, Any],
    sequence: int,
    short_map: dict[str, str],
    admitted_full_names: set[str],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """
    将单笔标准成交转换为 29 列行；若对手方无法唯一规范化，返回 (None, hold_info)。
    字段校验不通过时抛出 ValueError。
    """
    required = ("成交时间", "代码", "本方方向", "本方交易员", "对手方", "净价", "券面总额(万)", "清算速度")
    missing = [name for name in required if not str(item.get(name, "")).strip()]
    if missing:
        raise ValueError(f"第{sequence}笔成交缺少字段：{'、'.join(missing)}")

    direction = str(item["本方方向"]).strip()
    if direction not in ("买入", "卖出"):
        raise ValueError(f"第{sequence}笔成交的本方方向不支持：{direction}")

    trader = str(item["本方交易员"]).strip()
    trade_dt = _parse_trade_date(item["成交时间"], sequence)
    net_price = _parse_positive_float(item["净价"], "净价", sequence)
    amount_wan = _parse_positive_float(item["券面总额(万)"], "券面总额(万)", sequence)
    bond_code = str(item["代码"]).strip()
    deal_id = str(item.get("成交编号") or "").strip()

    resolved_cp, cp_note = resolve_counterparty(str(item["对手方"]), short_map, admitted_full_names)
    if not resolved_cp:
        return None, {
            "deal_id": deal_id,
            "bond_code": bond_code,
            "direction": direction,
            "raw_counterparty": str(item["对手方"]).strip(),
            "amount_wan": amount_wan,
            "net_price": net_price,
            "trade_date": trade_dt.strftime("%Y-%m-%d"),
            "status": "hold",
            "reason": cp_note,
        }

    row: dict[str, Any] = {col: "" for col in EXPORT_COLUMNS_29}
    row.update({
        "序号": str(sequence),
        "成交编号": deal_id,
        "交易场所*": "银行间",
        "债券代码*": bond_code,
        "交易类型*": "现券买卖",
        "交易方向*": direction,
        "对手方*": resolved_cp,
        "是否区间审批*": "否",
        "券面总额（万元）": amount_wan,
        "交易日期*": trade_dt.strftime("%Y-%m-%d"),
        "清算速度*": str(item["清算速度"]).strip(),
        "清算类型*": "全额清算",
        "净价（元/百元面值）": net_price,
        "结算方式*": "券款对付",
        "申请事由*": f"{trader}{direction}",
        "本方": str(item.get("本方") or "").strip(),
        "本方交易员": trader,
        "对手方交易员": str(item.get("对手方交易员") or "").strip(),
    })

    if direction == "买入":
        row.update({
            "投资组合*": f"其他债权投资-{trader}",
            "指定为FVTPL": "否",
            "业务模式": "收取合同现金流量和出售",
            "金融资产分类": "FVOCI",
        })
    else:
        sell_portfolio = (os.getenv("TICM_SELL_DEFAULT_PORTFOLIO") or "").strip() or DEFAULT_SELL_PORTFOLIO
        row.update({
            "投资组合*": sell_portfolio,
            "卖空券面（万元）": amount_wan,
        })

    # 允许用户/表格显式覆盖任意业务可选字段（含投资组合、金融资产分类、业务模式、FVTPL、申请事由、结算方式等）
    explicit_overrides = item.get("_overrides") if isinstance(item.get("_overrides"), dict) else {}
    for col_name, aliases in OVERRIDE_COLUMN_ALIASES.items():
        if col_name in explicit_overrides:
            row[col_name] = explicit_overrides[col_name]
            continue
        for key in aliases:
            if key in item and item[key] is not None:
                val = item[key]
                if isinstance(val, str):
                    if val.strip():
                        row[col_name] = val.strip()
                        break
                else:
                    row[col_name] = val
                    break

    if cp_note:
        row["_cp_note"] = cp_note
    return row, None


def build_import_xlsx_bytes(rows_29: list[dict[str, Any]]) -> bytes:
    """使用 openpyxl 生成标准 29 列 .xlsx（sheet='债券交易导入'，序号为文本，交易日期*为真日期单元格 YYYY/MM/DD）。"""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "债券交易导入"
    ws.append(list(EXPORT_COLUMNS_29))

    for seq, row_data in enumerate(rows_29, start=1):
        excel_row_idx = seq + 1
        for col_idx, col_name in enumerate(EXPORT_COLUMNS_29, start=1):
            val = row_data.get(col_name, "")
            cell = ws.cell(row=excel_row_idx, column=col_idx)
            if col_name == "序号":
                cell.value = str(seq)
                cell.number_format = "@"
            elif col_name == "交易日期*":
                cell.value = _parse_trade_date(val, seq)
                cell.number_format = "YYYY/MM/DD"
            else:
                cell.value = val

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


class BondImportLedger:
    """SQLite 防重台账与一次性 confirm_token 存储（按 deal_id 唯一索引）。"""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self._explicit_db = db_path

    @property
    def db_path(self) -> Path:
        if self._explicit_db is not None:
            return Path(self._explicit_db)
        env_p = (os.getenv("TICM_LEDGER_DB_PATH") or "").strip()
        return Path(env_p) if env_p else resolve_default_ledger_db()

    @contextmanager
    def _connect(self):
        p = self.db_path
        p.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(p))
        conn.row_factory = sqlite3.Row
        try:
            self._ensure_schema(conn)
            yield conn
        finally:
            conn.close()

    @staticmethod
    def _ensure_schema(conn: sqlite3.Connection) -> None:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS bond_import_ledger (
                deal_id TEXT PRIMARY KEY,
                hub_user_id TEXT NOT NULL,
                ticm_userid TEXT DEFAULT '',
                status TEXT NOT NULL,
                direction TEXT DEFAULT '',
                bond_code TEXT DEFAULT '',
                counterparty TEXT DEFAULT '',
                amount_wan REAL DEFAULT 0,
                net_price REAL DEFAULT 0,
                trade_date TEXT DEFAULT '',
                reason TEXT DEFAULT '',
                retry_count INTEGER DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS bond_import_tokens (
                token TEXT PRIMARY KEY,
                hub_user_id TEXT NOT NULL,
                rows_json TEXT NOT NULL,
                expires_at REAL NOT NULL,
                used INTEGER DEFAULT 0
            )
        """)
        conn.commit()

    def get_blocked_deal_ids(self, deal_ids: list[str]) -> dict[str, str]:
        clean = [d for d in deal_ids if d]
        if not clean:
            return {}
        with self._connect() as conn:
            placeholders = ",".join("?" for _ in clean)
            rows = conn.execute(
                f"SELECT deal_id, status FROM bond_import_ledger WHERE deal_id IN ({placeholders}) AND status IN ('imported', 'manual')",
                tuple(clean),
            ).fetchall()
            return {r["deal_id"]: r["status"] for r in rows}

    def upsert_entries(
        self,
        entries: list[dict[str, Any]],
        *,
        hub_user_id: str,
        ticm_userid: str = "",
        status: str,
        reason: str = "",
    ) -> None:
        now = _utc_now_z()
        with self._connect() as conn:
            for item in entries:
                deal_id = str(item.get("成交编号") or item.get("deal_id") or "").strip()
                if not deal_id:
                    continue
                conn.execute(
                    """
                    INSERT INTO bond_import_ledger (
                        deal_id, hub_user_id, ticm_userid, status, direction, bond_code,
                        counterparty, amount_wan, net_price, trade_date, reason, retry_count, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(deal_id) DO UPDATE SET
                        ticm_userid = CASE WHEN excluded.ticm_userid != '' THEN excluded.ticm_userid ELSE bond_import_ledger.ticm_userid END,
                        status = excluded.status,
                        reason = excluded.reason,
                        retry_count = bond_import_ledger.retry_count + 1,
                        updated_at = excluded.updated_at
                    """,
                    (
                        deal_id,
                        hub_user_id,
                        ticm_userid,
                        status,
                        str(item.get("交易方向*") or item.get("direction") or ""),
                        str(item.get("债券代码*") or item.get("bond_code") or ""),
                        str(item.get("对手方*") or item.get("raw_counterparty") or item.get("counterparty") or ""),
                        float(item.get("券面总额（万元）") or item.get("amount_wan") or 0.0),
                        float(item.get("净价（元/百元面值）") or item.get("net_price") or 0.0),
                        str(item.get("交易日期*") or item.get("trade_date") or ""),
                        reason or str(item.get("reason") or ""),
                        0,
                        now,
                        now,
                    ),
                )
            conn.commit()

    def create_confirm_token(self, hub_user_id: str, rows_29: list[dict[str, Any]]) -> str:
        tok = f"ticm_cfm_{uuid.uuid4().hex}"
        expires_at = time.time() + CONFIRM_TOKEN_TTL_SECONDS
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO bond_import_tokens (token, hub_user_id, rows_json, expires_at, used) VALUES (?, ?, ?, ?, 0)",
                (tok, hub_user_id, json.dumps(rows_29, ensure_ascii=False), expires_at),
            )
            conn.commit()
        return tok

    def consume_confirm_token(self, token: str, hub_user_id: str) -> list[dict[str, Any]]:
        clean_tok = (token or "").strip()
        if not clean_tok:
            raise TICMError("缺少 confirm_token", error_code="INVALID_ARGUMENT")
        with self._connect() as conn:
            row = conn.execute(
                "SELECT token, hub_user_id, rows_json, expires_at, used FROM bond_import_tokens WHERE token = ?",
                (clean_tok,),
            ).fetchone()
            if not row:
                raise TICMError("无效的 confirm_token", error_code="INVALID_TOKEN")
            if row["hub_user_id"] != hub_user_id:
                raise TICMError("无权使用他人生成的 confirm_token（越权拦截）", error_code="FORBIDDEN")
            if int(row["used"] or 0) != 0:
                raise TICMError("confirm_token 已使用，严禁重复提交", error_code="TOKEN_USED")
            if time.time() > float(row["expires_at"]):
                raise TICMError("confirm_token 已过期（超过 10 分钟），请重新调用 prepare_bond_deal_import", error_code="TOKEN_EXPIRED")
            conn.execute("UPDATE bond_import_tokens SET used = 1 WHERE token = ?", (clean_tok,))
            conn.commit()
            return json.loads(row["rows_json"])

    def query_records(self, hub_user_id: str, status: str = "", days: int = 7) -> list[dict[str, Any]]:
        safe_days = max(1, min(90, int(days)))
        cutoff = datetime.now(timezone.utc).timestamp() - safe_days * 86400
        cutoff_iso = datetime.fromtimestamp(cutoff, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._connect() as conn:
            clauses = ["hub_user_id = ?", "updated_at >= ?"]
            params: list[Any] = [hub_user_id, cutoff_iso]
            if status and status.strip():
                clauses.append("status = ?")
                params.append(status.strip())
            sql = (
                "SELECT deal_id, hub_user_id, ticm_userid, status, direction, bond_code, counterparty, "
                "amount_wan, net_price, trade_date, reason, retry_count, created_at, updated_at "
                f"FROM bond_import_ledger WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC"
            )
            return [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]


def prepare_bond_deal_import_flow(
    *,
    hub_user_id: str,
    ledger: BondImportLedger,
    xlsx_base64: str = "",
    pdf_files: list[dict[str, Any]] | None = None,
    raw_texts: list[str] | str | None = None,
    deals: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """执行只读解析、对手方规范化、29 列转换与防重台账比对，返回预览与 confirm_token。"""
    parsed = parse_deals_input(
        xlsx_base64=xlsx_base64,
        pdf_files=pdf_files,
        raw_texts=raw_texts,
        deals=deals,
    )
    has_personal_cred = has_personal_ticm_credentials()
    if not parsed:
        return {
            "ok": True,
            "success": True,
            "status": "noop",
            "ready_count": 0,
            "skipped_count": 0,
            "hold_count": 0,
            "has_sell_deals": False,
            "has_personal_credential": has_personal_cred,
            "preview_rows": [],
            "hold_items": [],
            "skipped_items": [],
            "confirm_token": "",
            "message": "未检测到待处理的成交单。",
        }

    deal_ids = [str(d.get("成交编号") or "").strip() for d in parsed]
    blocked_map = ledger.get_blocked_deal_ids(deal_ids)
    short_map, admitted_full_names = load_counterparty_registry()

    ready_rows: list[dict[str, Any]] = []
    hold_items: list[dict[str, Any]] = []
    skipped_items: list[dict[str, Any]] = []

    seq = 1
    for item in parsed:
        did = str(item.get("成交编号") or "").strip()
        if did and did in blocked_map:
            skipped_items.append({
                "deal_id": did,
                "bond_code": item.get("代码", ""),
                "direction": item.get("本方方向", ""),
                "reason": f"台账已存在({blocked_map[did]})，防重跳过",
            })
            continue
        row_29, hold_info = convert_to_29col_row(item, seq, short_map, admitted_full_names)
        if hold_info is not None:
            hold_items.append(hold_info)
            continue
        assert row_29 is not None
        ready_rows.append(row_29)
        seq += 1

    if hold_items:
        ledger.upsert_entries(hold_items, hub_user_id=hub_user_id, status="hold")

    preview_rows = []
    has_sell_deals = False
    unmapped_counterparties: list[str] = []
    for r in ready_rows:
        cp_note = str(r.pop("_cp_note", "") or "").strip()
        p_row = dict(r)
        notes: list[str] = []
        if cp_note:
            notes.append(cp_note)
            cp_val = str(r.get("对手方*") or "").strip()
            if cp_val and cp_val not in unmapped_counterparties:
                unmapped_counterparties.append(cp_val)
        if r.get("交易方向*") == "卖出":
            has_sell_deals = True
            notes.append("[复核] 卖出需人工核对持仓投组后再批量提交")
        if notes:
            p_row["review_note"] = "；".join(notes)
        preview_rows.append(p_row)

    if ready_rows:
        status = "ready"
        confirm_token = ledger.create_confirm_token(hub_user_id, ready_rows)
    elif hold_items:
        status = "all_held"
        confirm_token = ""
    else:
        status = "noop"
        confirm_token = ""

    return {
        "ok": True,
        "success": True,
        "status": status,
        "ready_count": len(ready_rows),
        "skipped_count": len(skipped_items),
        "hold_count": len(hold_items),
        "has_sell_deals": has_sell_deals,
        "unmapped_counterparties": unmapped_counterparties,
        "has_personal_credential": has_personal_cred,
        "preview_rows": preview_rows,
        "hold_items": hold_items,
        "skipped_items": skipped_items,
        "confirm_token": confirm_token,
    }


def _find_sppi_failed_indices(server_message: str, rows_29: list[dict[str, Any]]) -> set[int]:
    """从 TICM 返回的中文逐行校验失败消息中识别未通过 SPPI 测试的行索引（0-based）。"""
    failed: set[int] = set()
    for m in re.finditer(r"第\s*(\d+)\s*[行笔条]", server_message or ""):
        idx = int(m.group(1)) - 1
        if 0 <= idx < len(rows_29):
            failed.add(idx)
    if not failed:
        for idx, row in enumerate(rows_29):
            code = str(row.get("债券代码*") or "").strip()
            if code and code in (server_message or ""):
                failed.add(idx)
    if not failed and len(rows_29) == 1:
        failed.add(0)
    return failed


def submit_bond_deal_import_flow(
    *,
    hub_user_id: str,
    ledger: BondImportLedger,
    live_client: Any,
    confirm_token: str,
    explicit_confirm: bool,
    mock_mode: bool = False,
) -> dict[str, Any]:
    """两阶段确认提交：强校验 confirm_token 归属 + 强制个人 TICM 凭据 + SPPI 剔除重试 + 结果不明冻结。"""
    if not explicit_confirm:
        return {
            "ok": False,
            "success": False,
            "error_code": "CONFIRMATION_REQUIRED",
            "message": "必须显式传入 explicit_confirm=True 方可执行债券交易导入。",
        }

    # 写操作强制校验个人凭据（严禁兜底公共账号）
    ticm_userid, ticm_password = resolve_ticm_credentials(require_personal=True)
    rows_29 = ledger.consume_confirm_token(confirm_token, hub_user_id)
    if not rows_29:
        return {
            "ok": True,
            "success": True,
            "status": "noop",
            "imported_count": 0,
            "message": "待导入列表为空。",
        }

    if mock_mode:
        ledger.upsert_entries(rows_29, hub_user_id=hub_user_id, ticm_userid=ticm_userid, status="imported", reason="MOCK_MODE 导入成功")
        sell_notes = [
            f"[复核] 卖出 {r['债券代码*']} ({r['券面总额（万元）']}万) 请到资金系统核对持仓投组后再提交"
            for r in rows_29 if r.get("交易方向*") == "卖出"
        ]
        return {
            "ok": True,
            "success": True,
            "status": "imported",
            "mode": "mock",
            "imported_count": len(rows_29),
            "imported_deal_ids": [r.get("成交编号", "") for r in rows_29],
            "sell_review_notes": sell_notes,
            "message": f"[MOCK] 成功导入 {len(rows_29)} 笔现券交易。",
        }

    filename = f"bond_deal_import_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"

    def _upload_batch(batch: list[dict[str, Any]]) -> dict[str, Any]:
        xlsx_bytes = build_import_xlsx_bytes(batch)
        try:
            return live_client.upload_bond_deal_excel(xlsx_bytes, filename, ticm_userid, ticm_password)
        except TICMError as exc:
            if exc.error_code == "UNKNOWN_RESULT":
                ledger.upsert_entries(
                    batch,
                    hub_user_id=hub_user_id,
                    ticm_userid=ticm_userid,
                    status="manual",
                    reason="结果不明已冻结，请到资金系统人工核对，严禁重复导入",
                )
                return {
                    "ok": False,
                    "success": False,
                    "status": "manual_frozen",
                    "error_code": "UNKNOWN_RESULT",
                    "frozen_deal_ids": [r.get("成交编号", "") for r in batch],
                    "message": "结果不明已冻结，请到资金系统人工核对，严禁重复导入",
                }
            raise

    resp = _upload_batch(rows_29)
    if resp.get("status") == "manual_frozen":
        return resp

    code = str(resp.get("code") or "")
    server_msg = str(resp.get("message") or "")
    sppi_removed: list[dict[str, Any]] = []

    if code == "001" and "未进行SPPI测试" in server_msg:
        bad_indices = _find_sppi_failed_indices(server_msg, rows_29)
        if bad_indices:
            sppi_removed = [rows_29[i] for i in sorted(bad_indices)]
            ledger.upsert_entries(
                sppi_removed,
                hub_user_id=hub_user_id,
                ticm_userid=ticm_userid,
                status="hold",
                reason=server_msg,
            )
            remaining = [r for i, r in enumerate(rows_29) if i not in bad_indices]
            if not remaining:
                return {
                    "ok": False,
                    "success": False,
                    "status": "all_held_sppi",
                    "error_code": "SPPI_REQUIRED",
                    "server_message": server_msg,
                    "hold_deal_ids": [r.get("成交编号", "") for r in sppi_removed],
                    "message": f"全部成交因未进行SPPI测试已挂起: {server_msg}",
                }
            resp = _upload_batch(remaining)
            if resp.get("status") == "manual_frozen":
                return resp
            rows_29 = remaining
            code = str(resp.get("code") or "")
            server_msg = str(resp.get("message") or "")

    if code == "000":
        ledger.upsert_entries(rows_29, hub_user_id=hub_user_id, ticm_userid=ticm_userid, status="imported", reason="导入成功")
        sell_notes = [
            f"[复核] 卖出 {r['债券代码*']} ({r['券面总额（万元）']}万) 请到资金系统核对持仓投组后再提交"
            for r in rows_29 if r.get("交易方向*") == "卖出"
        ]
        return {
            "ok": True,
            "success": True,
            "status": "partial_imported" if sppi_removed else "imported",
            "imported_count": len(rows_29),
            "imported_deal_ids": [r.get("成交编号", "") for r in rows_29],
            "sppi_held_count": len(sppi_removed),
            "sppi_held_deal_ids": [r.get("成交编号", "") for r in sppi_removed],
            "sell_review_notes": sell_notes,
            "server_message": server_msg,
            "message": f"成功导入 {len(rows_29)} 笔现券交易" + (f"（已剔除 {len(sppi_removed)} 笔未做SPPI测试挂起）" if sppi_removed else ""),
        }

    # 其他 001：整批不落 imported，原样返回中文 server_message
    return {
        "ok": False,
        "success": False,
        "status": "rejected",
        "error_code": "TICM_VALIDATION_ERROR",
        "code": code,
        "server_message": server_msg,
        "message": server_msg or "TICM 逐行校验失败，整批未落库",
    }
