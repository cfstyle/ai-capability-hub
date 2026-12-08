# -*- coding: utf-8 -*-
"""TICM 本行固化口径只读查询引擎（MySQL SQLAlchemy + 高保真 MOCK_MODE）。

安全边界：
- 仅执行白名单参数化 SELECT，绝不拼接用户原始 SQL。
- 自动尝试设置会话只读（SET SESSION TRANSACTION READ ONLY），并配合独立只读 MySQL 账号双保险。
- 错误信息脱敏，绝不回显连接串、密码或完整 SQL 参数。
"""
from __future__ import annotations

import logging
import os
import threading
from collections import defaultdict
from typing import Any
from urllib.parse import quote_plus

try:
    from sqlalchemy import create_engine, text
    from sqlalchemy.exc import SQLAlchemyError
    HAS_SA = True
except ImportError:  # pragma: no cover - 离线单元测试允许无 sqlalchemy
    create_engine = text = None
    HAS_SA = False

    class SQLAlchemyError(Exception):
        pass

from calibers import (
    BALANCE_GROUP_BY_MAP,
    BOUNDARY_WARNINGS,
    CALIBER_FORMULAS,
    INCOME_GROUP_BY_MAP,
    MODULE_LABELS,
    SQL_TRADE_LEDGER_CTE,
    SQL_TRADE_LEDGER_SUMMARY,
    UNIT_DICTIONARY,
    build_envelope,
    validate_date,
)
from ticm_live import sanitize_message

LOG = logging.getLogger("ticm_query.db")


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


# ---------------------------------------------------------------- 高保真脱敏基线（MOCK_MODE）
_MOCK_DATE = "2026-11-12"

_MOCK_FRESHNESS_BATCHES: list[dict[str, Any]] = [
    {"module_name": "bond_trade", "status": "SUCCESS", "expected_count": 48, "received_count": 48, "started_at": "2026-11-12 07:35:01", "ended_at": "2026-11-12 07:35:08", "error_message": None},
    {"module_name": "voucher", "status": "SUCCESS", "expected_count": 62, "received_count": 62, "started_at": "2026-11-12 07:35:09", "ended_at": "2026-11-12 07:35:15", "error_message": None},
    {"module_name": "ledger", "status": "SUCCESS", "expected_count": 214, "received_count": 214, "started_at": "2026-11-12 07:35:16", "ended_at": "2026-11-12 07:35:25", "error_message": None},
    {"module_name": "bond_invest", "status": "SUCCESS", "expected_count": 635, "received_count": 635, "started_at": "2026-11-12 07:35:26", "ended_at": "2026-11-12 07:35:40", "error_message": None},
    {"module_name": "other_invest", "status": "SUCCESS", "expected_count": 12, "received_count": 12, "started_at": "2026-11-12 07:35:41", "ended_at": "2026-11-12 07:35:45", "error_message": None},
    {"module_name": "bond_sell_detail", "status": "SUCCESS", "expected_count": 19, "received_count": 19, "started_at": "2026-11-12 07:35:46", "ended_at": "2026-11-12 07:35:50", "error_message": None},
    {"module_name": "accrual", "status": "SUCCESS", "expected_count": 521, "received_count": 521, "started_at": "2026-11-12 07:35:51", "ended_at": "2026-11-12 07:36:18", "error_message": None},
    {"module_name": "valuation", "status": "SUCCESS", "expected_count": 521, "received_count": 521, "started_at": "2026-11-12 07:36:19", "ended_at": "2026-11-12 07:36:35", "error_message": None},
]

_MOCK_BALANCE_ROWS: list[dict[str, Any]] = [
    {
        "etl_dt": _MOCK_DATE, "序号": 1, "金融资产分类": "债权投资", "受托单位": "中债登",
        "资产编码": "240011", "资产名称": "24附息国债11", "发行人名称": "中华人民共和国财政部",
        "业务编码": "SQ320682202605120001", "记账品种": "国家债券",
        "券面金额": 300000000.00, "投资余额": 304200000.00, "购买日": "2024-05-25",
        "到期日": "2034-05-25", "剩余期限（天）": 2751, "应收未收利息": 3180000.00,
        "行权方式": "", "发行价总额（万元）": 30000.00, "名义利率(%)": 2.2700,
        "实际利率(%)": 2.2150, "下一收息日": "2026-11-25", "计息方式": "按半年付息",
        "估值净价": 103.85, "市值": 311550000.00, "久期": 6.8420,
        "公允价值变动": 0.00, "浮动盈亏": 7350000.00, "主体评级": "", "PVBP": 2.0840, "人员": "交易员甲",
    },
    {
        "etl_dt": _MOCK_DATE, "序号": 2, "金融资产分类": "其他债权投资", "受托单位": "中债登",
        "资产编码": "240210", "资产名称": "24国开10", "发行人名称": "国家开发银行",
        "业务编码": "SQ320682202606180008", "记账品种": "政策性金融债券",
        "券面金额": 200000000.00, "投资余额": 205100000.00, "购买日": "2024-06-20",
        "到期日": "2034-06-20", "剩余期限（天）": 2777, "应收未收利息": 1820000.00,
        "行权方式": "", "发行价总额（万元）": 20000.00, "名义利率(%)": 2.3500,
        "实际利率(%)": 2.2900, "下一收息日": "2027-06-20", "计息方式": "按年付息",
        "估值净价": 104.20, "市值": 208400000.00, "久期": 6.6120,
        "公允价值变动": 3300000.00, "浮动盈亏": 6600000.00, "主体评级": "", "PVBP": 1.3520, "人员": "交易员乙",
    },
    {
        "etl_dt": _MOCK_DATE, "序号": 3, "金融资产分类": "债权投资", "受托单位": "中债登",
        "资产编码": "2371198", "资产名称": "23江苏债18", "发行人名称": "江苏省财政厅",
        "业务编码": "SQ320682202509100012", "记账品种": "地方政府债",
        "券面金额": 500000000.00, "投资余额": 502500000.00, "购买日": "2023-09-12",
        "到期日": "2030-09-12", "剩余期限（天）": 1400, "应收未收利息": 2250000.00,
        "行权方式": "", "发行价总额（万元）": 50000.00, "名义利率(%)": 2.7200,
        "实际利率(%)": 2.6800, "下一收息日": "2027-03-12", "计息方式": "按半年付息",
        "估值净价": 103.65, "市值": 518250000.00, "久期": 3.5800,
        "公允价值变动": 0.00, "浮动盈亏": 15750000.00, "主体评级": "AAA", "PVBP": 1.8110, "人员": "交易员丙",
    },
    {
        "etl_dt": _MOCK_DATE, "序号": 4, "金融资产分类": "交易性", "受托单位": "",
        "资产编码": "001234", "资产名称": "示例纯债基金A", "发行人名称": "示例基金管理有限公司",
        "业务编码": "SQ320682202603010005", "记账品种": "债券基金",
        "券面金额": 100000000.00, "投资余额": 102400000.00, "购买日": "2026-03-01",
        "到期日": None, "剩余期限（天）": None, "应收未收利息": 0.00,
        "行权方式": "", "发行价总额（万元）": None, "名义利率(%)": None,
        "实际利率(%)": None, "下一收息日": "", "计息方式": "",
        "估值净价": None, "市值": None, "久期": None,
        "公允价值变动": 2400000.00, "浮动盈亏": 0.00, "主体评级": "", "PVBP": None, "人员": "交易员丁",
    },
]

_MOCK_TEMPLATE_SUMMARY: list[dict[str, Any]] = [
    {"etl_dt": _MOCK_DATE, "order_id": 1, "rn": "1.2", "category": "1.1-债券", "资产类型": "国家债券", "券面金额": 300000000.00, "投资余额": 304200000.00, "公允价值变动": 0.00, "浮动盈亏": 7850000.00, "加权利率": 2.2150, "加权久期": 6.8420},
    {"etl_dt": _MOCK_DATE, "order_id": 2, "rn": "1.3", "category": "1.1-债券", "资产类型": "地方政府债", "券面金额": 500000000.00, "投资余额": 502500000.00, "公允价值变动": 0.00, "浮动盈亏": 16250000.00, "加权利率": 2.6800, "加权久期": 3.5800},
    {"etl_dt": _MOCK_DATE, "order_id": 3, "rn": "1.4", "category": "1.1-债券", "资产类型": "政策性金融债券", "券面金额": 200000000.00, "投资余额": 205100000.00, "公允价值变动": 3300000.00, "浮动盈亏": 7100000.00, "加权利率": 2.2900, "加权久期": 6.6120},
    {"etl_dt": _MOCK_DATE, "order_id": 4, "rn": "1.7", "category": "1.3-其他", "资产类型": "债券基金", "券面金额": 100000000.00, "投资余额": 102400000.00, "公允价值变动": 2400000.00, "浮动盈亏": 0.00, "加权利率": 0.0000, "加权久期": 0.0000},
    {"etl_dt": _MOCK_DATE, "order_id": 5, "rn": "1.5.99", "category": "1.5-合计", "资产类型": "合计", "券面金额": 1100000000.00, "投资余额": 1114200000.00, "公允价值变动": 5700000.00, "浮动盈亏": 31200000.00, "加权利率": 2.2345, "加权久期": 4.7021},
]

_MOCK_INCOME_ROWS: list[dict[str, Any]] = [
    {"etl_dt": _MOCK_DATE, "accountdate": "2026-10-20", "secid": "240011", "secname": "24附息国债11", "secsubtype": "国家债券", "abstract": "付息", "income": 3405000.00, "income1": 0.00, "acctype": "债权投资", "remark": "2026"},
    {"etl_dt": _MOCK_DATE, "accountdate": "2026-11-10", "secid": "240210", "secname": "24国开10", "secsubtype": "政策性金融债券", "abstract": "卖出", "income": 612000.00, "income1": 1850000.00, "acctype": "其他债权投资", "remark": "2026"},
    {"etl_dt": _MOCK_DATE, "accountdate": "2026-11-11", "secid": "001234", "secname": "示例纯债基金A", "secsubtype": "债券基金", "abstract": "付息", "income": 420000.00, "income1": 0.00, "acctype": "交易性", "remark": "2026"},
    {"etl_dt": _MOCK_DATE, "accountdate": "2026-11-01", "secid": "2371198", "secname": "23江苏债18", "secsubtype": "地方政府债", "abstract": "计息", "income": 1120000.00, "income1": 0.00, "acctype": "债权投资", "remark": "2026"},
    {"etl_dt": _MOCK_DATE, "accountdate": "2026-10-31", "secid": "TAX202610", "secname": "人工增值税调整", "secsubtype": "政策性金融债券", "abstract": "计税", "income": -125000.00, "income1": 0.00, "acctype": "其他债权投资", "remark": "计税填报"},
]

_MOCK_TRADE_SUMMARY: list[dict[str, Any]] = [
    {"人员": "交易员甲", "姓名": "交易员甲", "买入笔数": 14, "买入金额_万元": 82000.0, "卖出笔数": 9, "卖出金额_万元": 52000.0, "资本利得_元": 4250000.0, "浮盈_元": 7350000.0, "持仓_万元": 30000.0, "合计_元": 11600000.0},
    {"人员": "交易员乙", "姓名": "交易员乙", "买入笔数": 11, "买入金额_万元": 65000.0, "卖出笔数": 7, "卖出金额_万元": 45000.0, "资本利得_元": 3180000.0, "浮盈_元": 6600000.0, "持仓_万元": 20000.0, "合计_元": 9780000.0},
    {"人员": "交易员丙", "姓名": "交易员丙", "买入笔数": 8, "买入金额_万元": 70000.0, "卖出笔数": 3, "卖出金额_万元": 20000.0, "资本利得_元": 1120000.0, "浮盈_元": 15750000.0, "持仓_万元": 50000.0, "合计_元": 16870000.0},
]

_MOCK_TRADE_DETAILS: list[dict[str, Any]] = [
    {
        "b_sq": "SQ320682202606180008", "b_dealdate": "2026-06-18", "b_prinamt": 20000.0,
        "b_secid": "240210", "b_secname": "24国开10", "b_myield": 2.2900, "b_cprice": 100.85,
        "b_remark_sub": "配置长端政金债", "s_sq": "SQ320682202611100003", "s_dealdate": "2026-11-10",
        "s_prinamt": 10000.0, "s_myield": 2.1100, "s_cprice": 102.70, "s_remark_sub": "止盈兑现",
        "trader": "交易员乙", "capital_gain": 1850000.0,
    },
]


class TICMRepository:
    """只读 MySQL 仓库（支持按需动态读取环境变量与 MOCK_MODE 离线演示）。"""

    def __init__(self) -> None:
        self._engine: Any = None
        self._engine_sig: tuple[Any, ...] | None = None
        self._lock = threading.Lock()

    @property
    def mock_mode(self) -> bool:
        return _parse_bool(os.getenv("MOCK_MODE"), False)

    @property
    def profile(self) -> str:
        return (os.getenv("TICM_PROFILE") or "rugao").strip().lower()

    @property
    def env_name(self) -> str:
        val = (os.getenv("NEW_TICM_ENV") or "prod").strip().lower()
        return val if val in ("prod", "test") else "prod"

    @property
    def max_rows(self) -> int:
        try:
            return max(1, min(500, int(os.getenv("TICM_MAX_ROWS") or "100")))
        except ValueError:
            return 100

    @property
    def timeout(self) -> int:
        try:
            return max(5, int(os.getenv("TICM_TIMEOUT_SECONDS") or "30"))
        except ValueError:
            return 30

    @property
    def host(self) -> str:
        return (os.getenv("TICM_DB_HOST") or "").strip()

    @property
    def port(self) -> int:
        try:
            return int(os.getenv("TICM_DB_PORT") or "3306")
        except ValueError:
            return 3306

    @property
    def db_name(self) -> str:
        return (os.getenv("TICM_DB_NAME") or "ticm_helper").strip()

    @property
    def user(self) -> str:
        return (os.getenv("TICM_DB_USER") or "").strip()

    @property
    def password(self) -> str:
        return os.getenv("TICM_DB_PASSWORD") or ""

    @property
    def trader_list(self) -> list[str]:
        raw = (os.getenv("TICM_TRADER_LIST") or "").strip()
        if not raw:
            return []
        return [x.strip() for x in raw.split(",") if x.strip()]

    @property
    def db_configured(self) -> bool:
        return bool(self.host and self.user and self.db_name)

    def _require_rugao(self) -> None:
        if self.profile != "rugao":
            raise PermissionError("当前 TICM_PROFILE=generic（跨行通用模式），已禁用本行 MySQL 固化口径工具，请改用 ticm_live_* 工具。")

    def _get_engine(self):
        if not HAS_SA:
            raise RuntimeError("运行环境缺少 sqlalchemy 依赖，无法连接 MySQL")
        host, port, db_name, user, password, timeout = (
            self.host, self.port, self.db_name, self.user, self.password, self.timeout
        )
        if not (host and user and db_name):
            raise RuntimeError("缺少 MySQL 只读配置（TICM_DB_HOST / TICM_DB_USER / TICM_DB_NAME）")
        sig = (host, port, db_name, user, password, timeout)
        with self._lock:
            if self._engine is not None and self._engine_sig == sig:
                return self._engine
            if self._engine is not None:
                try:
                    self._engine.dispose()
                except Exception:
                    pass
            user_enc = quote_plus(user)
            pwd_enc = quote_plus(password)
            url = f"mysql+pymysql://{user_enc}:{pwd_enc}@{host}:{port}/{db_name}?charset=utf8mb4"
            self._engine = create_engine(
                url,
                pool_pre_ping=True,
                pool_size=3,
                max_overflow=2,
                connect_args={"connect_timeout": timeout, "read_timeout": timeout},
            )
            self._engine_sig = sig
            return self._engine

    def _fetchall(self, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        engine = self._get_engine()
        try:
            with engine.connect() as conn:
                try:
                    conn.execute(text("SET SESSION TRANSACTION READ ONLY"))
                except Exception:
                    pass
                res = conn.execute(text(sql), params or {})
                return [dict(r._mapping) for r in res.fetchall()]
        except SQLAlchemyError as exc:
            root = getattr(exc, "orig", exc)
            msg = str(root).split("[SQL:")[0].strip()
            raise RuntimeError(f"MySQL 只读查询失败: {sanitize_message(msg, 200)}") from None

    def _latest_date(self) -> str:
        if self.mock_mode:
            return _MOCK_DATE
        rows = self._fetchall("SELECT MAX(etl_dt) AS dt FROM report_inv_his")
        dt = rows[0].get("dt") if rows else None
        if not dt:
            raise RuntimeError("report_inv_his 暂无可用快照数据")
        return validate_date(str(dt), "latest_etl_dt")

    # ---------------------------------------------------------------- 1. 新鲜度与 B3 检查
    def check_data_freshness(self, business_date: str | None = None) -> dict[str, Any]:
        self._require_rugao()
        target_dt = validate_date(business_date, "business_date") if business_date else self._latest_date()
        if self.mock_mode:
            return build_envelope(
                source="mock_rugao_mysql",
                as_of_date=target_dt,
                warnings=[BOUNDARY_WARNINGS["B3"]],
                summary={
                    "environment": self.env_name,
                    "target_date": target_dt,
                    "latest_report_inv_his": _MOCK_DATE,
                    "latest_report_summary": _MOCK_DATE,
                    "latest_inv_detail": _MOCK_DATE,
                    "latest_other_position": _MOCK_DATE,
                    "is_afternoon_provisional": False,
                    "modules_total": 8,
                    "modules_success": 8,
                    "modules_failed": 0,
                },
                rows=_MOCK_FRESHNESS_BATCHES,
            )

        latest_inv = self._fetchall("SELECT MAX(etl_dt) AS dt FROM report_inv_his")[0].get("dt")
        latest_sum = self._fetchall("SELECT MAX(etl_dt) AS dt FROM report_summary")[0].get("dt")
        latest_inc = self._fetchall("SELECT MAX(etl_dt) AS dt FROM inv_detail")[0].get("dt")
        latest_other = self._fetchall(
            "SELECT MAX(etl_dt) AS dt FROM new_ticm_other_position WHERE etl_dt <= :dt",
            {"dt": target_dt},
        )[0].get("dt")

        batch_rows = self._fetchall(
            """
            SELECT b.module_name, b.status, b.expected_count, b.received_count,
                   b.started_at, b.ended_at, b.error_message
            FROM new_ticm_fetch_batch b
            INNER JOIN (
                SELECT module_name, MAX(started_at) AS max_started
                FROM new_ticm_fetch_batch
                WHERE environment = :env AND business_date = :dt
                GROUP BY module_name
            ) latest ON b.module_name = latest.module_name AND b.started_at = latest.max_started
            WHERE b.environment = :env AND b.business_date = :dt
            ORDER BY b.module_name
            """,
            {"env": self.env_name, "dt": target_dt},
        )
        by_mod = {r["module_name"]: r for r in batch_rows}
        modules_view = []
        for mod, label in MODULE_LABELS.items():
            rec = by_mod.get(mod)
            modules_view.append({
                "module_name": mod,
                "module_label": label,
                "status": rec["status"] if rec else "MISSING",
                "expected_count": rec["expected_count"] if rec else None,
                "received_count": rec["received_count"] if rec else None,
                "started_at": rec["started_at"] if rec else None,
                "ended_at": rec["ended_at"] if rec else None,
                "error_message": rec["error_message"] if rec else None,
            })

        other_status = (by_mod.get("other_invest") or {}).get("status")
        is_provisional = bool(latest_other and str(latest_other) < target_dt) or other_status in ("FAILED", "MISSING")
        warnings = []
        if is_provisional:
            warnings.append(
                f"检测到 {target_dt} 疑似为下午临时报表：other_invest 状态={other_status or 'MISSING'}，"
                f"最新可用其他投资快照日={latest_other}（{BOUNDARY_WARNINGS['B3']}）"
            )

        return build_envelope(
            source="rugao_mysql",
            as_of_date=target_dt,
            warnings=warnings or None,
            summary={
                "environment": self.env_name,
                "target_date": target_dt,
                "latest_report_inv_his": str(latest_inv) if latest_inv else None,
                "latest_report_summary": str(latest_sum) if latest_sum else None,
                "latest_inv_detail": str(latest_inc) if latest_inc else None,
                "latest_other_position": str(latest_other) if latest_other else None,
                "is_afternoon_provisional": is_provisional,
                "modules_total": len(MODULE_LABELS),
                "modules_success": sum(1 for m in modules_view if m["status"] == "SUCCESS"),
                "modules_empty": sum(1 for m in modules_view if m["status"] == "EMPTY"),
                "modules_failed_or_missing": sum(1 for m in modules_view if m["status"] in ("FAILED", "MISSING")),
            },
            rows=modules_view,
        )

    # ---------------------------------------------------------------- 2. 投资余额表查询
    def query_bond_balance(
        self,
        *,
        etl_dt: str | None = None,
        group_by: str | None = None,
        asset_class: str | None = None,
        secsubtype: str | None = None,
        trader: str | None = None,
        rating: str | None = None,
        issuer_keyword: str | None = None,
        secid: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        self._require_rugao()
        target_dt = validate_date(etl_dt, "etl_dt") if etl_dt else self._latest_date()
        safe_limit = max(1, min(self.max_rows, int(limit)))
        safe_offset = max(0, int(offset))

        if group_by and group_by not in BALANCE_GROUP_BY_MAP:
            raise ValueError(f"不支持的 group_by={group_by!r}，允许值: {', '.join(BALANCE_GROUP_BY_MAP.keys())}")

        if self.mock_mode:
            rows = list(_MOCK_BALANCE_ROWS)
            if asset_class:
                rows = [r for r in rows if r["金融资产分类"] == asset_class]
            if secsubtype:
                rows = [r for r in rows if r["记账品种"] == secsubtype]
            if trader:
                rows = [r for r in rows if (r.get("人员") or "").replace(" ", "") == trader.replace(" ", "")]
            if rating:
                rows = [r for r in rows if r.get("主体评级") == rating]
            if issuer_keyword:
                rows = [r for r in rows if issuer_keyword in (r.get("发行人名称") or "")]
            if secid:
                rows = [r for r in rows if r.get("资产编码") == secid]

            if group_by:
                grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
                for r in rows:
                    key = str(r.get(group_by) or "未归属")
                    grouped[key].append(r)
                out = []
                for k, grp in grouped.items():
                    bal = sum(float(x.get("投资余额") or 0) for x in grp)
                    w_rate = round(sum(float(x.get("投资余额") or 0) * float(x.get("实际利率(%)") or 0) for x in grp) / bal, 4) if bal else 0.0
                    w_dur = round(sum(float(x.get("投资余额") or 0) * float(x.get("久期") or 0) for x in grp) / bal, 4) if bal else 0.0
                    out.append({
                        group_by: k,
                        "笔数": len(grp),
                        "券面金额": round(sum(float(x.get("券面金额") or 0) for x in grp), 2),
                        "投资余额": round(bal, 2),
                        "市值": round(sum(float(x.get("市值") or 0) for x in grp), 2),
                        "公允价值变动": round(sum(float(x.get("公允价值变动") or 0) for x in grp), 2),
                        "浮动盈亏": round(sum(float(x.get("浮动盈亏") or 0) for x in grp), 2),
                        "加权利率": w_rate,
                        "加权久期": w_dur,
                    })
                return build_envelope(
                    source="mock_rugao_mysql",
                    as_of_date=target_dt,
                    caliber=CALIBER_FORMULAS["visible"],
                    units={k: UNIT_DICTIONARY[k] for k in ("券面金额", "投资余额", "市值", "公允价值变动", "浮动盈亏", "加权利率", "加权久期")},
                    summary={"group_by": group_by, "group_count": len(out), "matched_positions": len(rows)},
                    rows=out,
                )

            paged = rows[safe_offset:safe_offset + safe_limit]
            return build_envelope(
                source="mock_rugao_mysql",
                as_of_date=target_dt,
                caliber=CALIBER_FORMULAS["visible"],
                units={k: UNIT_DICTIONARY[k] for k in ("券面金额", "投资余额", "市值", "公允价值变动", "浮动盈亏", "实际利率(%)", "久期")},
                summary={"total_matched": len(rows), "returned": len(paged), "offset": safe_offset, "limit": safe_limit},
                rows=paged,
            )

        where = ["etl_dt = :etl_dt"]
        params: dict[str, Any] = {"etl_dt": target_dt}
        if asset_class:
            where.append("`金融资产分类` = :asset_class")
            params["asset_class"] = asset_class.strip()
        if secsubtype:
            where.append("`记账品种` = :secsubtype")
            params["secsubtype"] = secsubtype.strip()
        if trader:
            where.append("REPLACE(`人员`, ' ', '') = :trader")
            params["trader"] = trader.replace(" ", "").strip()
        if rating:
            where.append("`主体评级` = :rating")
            params["rating"] = rating.strip()
        if issuer_keyword:
            where.append("`发行人名称` LIKE :issuer_kw")
            params["issuer_kw"] = f"%{issuer_keyword.strip()}%"
        if secid:
            where.append("`资产编码` = :secid")
            params["secid"] = secid.strip()
        where_sql = " AND ".join(where)

        if group_by:
            col_expr = BALANCE_GROUP_BY_MAP[group_by]
            sql = f"""
                SELECT
                    {col_expr} AS `{group_by}`,
                    COUNT(1) AS 笔数,
                    ROUND(SUM(COALESCE(`券面金额`, 0)), 2) AS 券面金额,
                    ROUND(SUM(COALESCE(`投资余额`, 0)), 2) AS 投资余额,
                    ROUND(SUM(COALESCE(`市值`, 0)), 2) AS 市值,
                    ROUND(SUM(COALESCE(`公允价值变动`, 0)), 2) AS 公允价值变动,
                    ROUND(SUM(COALESCE(`浮动盈亏`, 0)), 2) AS 浮动盈亏,
                    ROUND(SUM(COALESCE(`投资余额`, 0) * COALESCE(`实际利率(%)`, 0)) / NULLIF(SUM(COALESCE(`投资余额`, 0)), 0), 4) AS 加权利率,
                    ROUND(SUM(COALESCE(`投资余额`, 0) * COALESCE(`久期`, 0)) / NULLIF(SUM(COALESCE(`投资余额`, 0)), 0), 4) AS 加权久期
                FROM report_inv_his
                WHERE {where_sql}
                GROUP BY {col_expr}
                ORDER BY 投资余额 DESC
            """
            rows = self._fetchall(sql, params)
            return build_envelope(
                source="rugao_mysql",
                as_of_date=target_dt,
                caliber=CALIBER_FORMULAS["visible"],
                units={k: UNIT_DICTIONARY[k] for k in ("券面金额", "投资余额", "市值", "公允价值变动", "浮动盈亏", "加权利率", "加权久期")},
                summary={"group_by": group_by, "group_count": len(rows), "total_positions": sum(int(r["笔数"]) for r in rows)},
                rows=rows,
            )

        total_rows = int(self._fetchall(f"SELECT COUNT(1) AS cnt FROM report_inv_his WHERE {where_sql}", params)[0]["cnt"])
        params["limit_val"] = safe_limit
        params["offset_val"] = safe_offset
        detail_sql = f"""
            SELECT * FROM report_inv_his
            WHERE {where_sql}
            ORDER BY `序号` ASC
            LIMIT :limit_val OFFSET :offset_val
        """
        rows = self._fetchall(detail_sql, params)
        return build_envelope(
            source="rugao_mysql",
            as_of_date=target_dt,
            caliber=CALIBER_FORMULAS["visible"],
            units={k: UNIT_DICTIONARY[k] for k in ("券面金额", "投资余额", "市值", "公允价值变动", "浮动盈亏", "实际利率(%)", "久期")},
            summary={"total_matched": total_rows, "returned": len(rows), "offset": safe_offset, "limit": safe_limit, "has_more": (safe_offset + len(rows)) < total_rows},
            rows=rows,
        )

    # ---------------------------------------------------------------- 3. 两套口径余额汇总
    def query_balance_summary(self, *, caliber: str = "visible", etl_dt: str | None = None) -> dict[str, Any]:
        self._require_rugao()
        cal = (caliber or "visible").strip().lower()
        if cal not in ("visible", "template"):
            raise ValueError("caliber 必须为 'visible'（可见报表口径）或 'template'（辅助模板口径）")
        target_dt = validate_date(etl_dt, "etl_dt") if etl_dt else self._latest_date()

        if self.mock_mode:
            if cal == "template":
                return build_envelope(
                    source="mock_rugao_mysql",
                    as_of_date=target_dt,
                    caliber=CALIBER_FORMULAS["template"],
                    units={k: UNIT_DICTIONARY[k] for k in ("券面金额", "投资余额", "公允价值变动", "浮动盈亏", "加权利率", "加权久期")},
                    summary={"row_count": len(_MOCK_TEMPLATE_SUMMARY), "total_floating_profit": 31200000.00},
                    rows=_MOCK_TEMPLATE_SUMMARY,
                )
            # visible: 基于 _MOCK_BALANCE_ROWS 实时聚合
            by_key: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
            for r in _MOCK_BALANCE_ROWS:
                by_key[(r["记账品种"], r["金融资产分类"])].append(r)
            out = []
            for (kind, cls), grp in by_key.items():
                bal = sum(float(x["投资余额"] or 0) for x in grp)
                out.append({
                    "记账品种": kind, "金融资产分类": cls,
                    "券面金额": round(sum(float(x["券面金额"] or 0) for x in grp), 2),
                    "投资余额": round(bal, 2),
                    "公允价值变动": round(sum(float(x["公允价值变动"] or 0) for x in grp), 2),
                    "浮动盈亏": round(sum(float(x["浮动盈亏"] or 0) for x in grp), 2),
                    "加权利率": round(sum(float(x["投资余额"] or 0) * float(x["实际利率(%)"] or 0) for x in grp) / bal, 4) if bal else 0.0,
                    "加权久期": round(sum(float(x["投资余额"] or 0) * float(x["久期"] or 0) for x in grp) / bal, 4) if bal else 0.0,
                })
            total_fp = round(sum(x["浮动盈亏"] for x in out), 2)
            return build_envelope(
                source="mock_rugao_mysql",
                as_of_date=target_dt,
                caliber=CALIBER_FORMULAS["visible"],
                units={k: UNIT_DICTIONARY[k] for k in ("券面金额", "投资余额", "公允价值变动", "浮动盈亏", "加权利率", "加权久期")},
                summary={"row_count": len(out), "total_floating_profit": total_fp},
                rows=out,
            )

        if cal == "template":
            rows = self._fetchall(
                """
                SELECT order_id, rn, category, `资产类型`, `券面金额`, `投资余额`,
                       `公允价值变动`, `浮动盈亏`, `加权利率`, `加权久期`
                FROM report_summary
                WHERE etl_dt = :etl_dt
                ORDER BY order_id ASC
                """,
                {"etl_dt": target_dt},
            )
            return build_envelope(
                source="rugao_mysql",
                as_of_date=target_dt,
                caliber=CALIBER_FORMULAS["template"],
                units={k: UNIT_DICTIONARY[k] for k in ("券面金额", "投资余额", "公允价值变动", "浮动盈亏", "加权利率", "加权久期")},
                summary={"row_count": len(rows)},
                rows=rows,
            )

        # visible: 直接基于 report_inv_his 聚合，严格使用可见报表 Y 列（市值-投资余额+公允价值变动）
        rows = self._fetchall(
            """
            SELECT `记账品种`, `金融资产分类`,
                   ROUND(SUM(COALESCE(`券面金额`, 0)), 2) AS 券面金额,
                   ROUND(SUM(COALESCE(`投资余额`, 0)), 2) AS 投资余额,
                   ROUND(SUM(COALESCE(`市值`, 0)), 2) AS 市值,
                   ROUND(SUM(COALESCE(`公允价值变动`, 0)), 2) AS 公允价值变动,
                   ROUND(SUM(COALESCE(`浮动盈亏`, 0)), 2) AS 浮动盈亏,
                   ROUND(SUM(COALESCE(`投资余额`, 0) * COALESCE(`实际利率(%)`, 0)) / NULLIF(SUM(COALESCE(`投资余额`, 0)), 0), 4) AS 加权利率,
                   ROUND(SUM(COALESCE(`投资余额`, 0) * COALESCE(`久期`, 0)) / NULLIF(SUM(COALESCE(`投资余额`, 0)), 0), 4) AS 加权久期
            FROM report_inv_his
            WHERE etl_dt = :etl_dt
            GROUP BY `记账品种`, `金融资产分类`
            UNION ALL
            SELECT CASE WHEN `记账品种` IN ('同业存单', '债券基金') THEN '其他投资合计' ELSE '债券合计' END AS 记账品种,
                   NULL AS 金融资产分类,
                   ROUND(SUM(COALESCE(`券面金额`, 0)), 2),
                   ROUND(SUM(COALESCE(`投资余额`, 0)), 2),
                   ROUND(SUM(COALESCE(`市值`, 0)), 2),
                   ROUND(SUM(COALESCE(`公允价值变动`, 0)), 2),
                   ROUND(SUM(COALESCE(`浮动盈亏`, 0)), 2),
                   ROUND(SUM(COALESCE(`投资余额`, 0) * COALESCE(`实际利率(%)`, 0)) / NULLIF(SUM(COALESCE(`投资余额`, 0)), 0), 4),
                   ROUND(SUM(COALESCE(`投资余额`, 0) * COALESCE(`久期`, 0)) / NULLIF(SUM(COALESCE(`投资余额`, 0)), 0), 4)
            FROM report_inv_his
            WHERE etl_dt = :etl_dt
            GROUP BY CASE WHEN `记账品种` IN ('同业存单', '债券基金') THEN '其他投资合计' ELSE '债券合计' END
            UNION ALL
            SELECT '合计', NULL,
                   ROUND(SUM(COALESCE(`券面金额`, 0)), 2),
                   ROUND(SUM(COALESCE(`投资余额`, 0)), 2),
                   ROUND(SUM(COALESCE(`市值`, 0)), 2),
                   ROUND(SUM(COALESCE(`公允价值变动`, 0)), 2),
                   ROUND(SUM(COALESCE(`浮动盈亏`, 0)), 2),
                   ROUND(SUM(COALESCE(`投资余额`, 0) * COALESCE(`实际利率(%)`, 0)) / NULLIF(SUM(COALESCE(`投资余额`, 0)), 0), 4),
                   ROUND(SUM(COALESCE(`投资余额`, 0) * COALESCE(`久期`, 0)) / NULLIF(SUM(COALESCE(`投资余额`, 0)), 0), 4)
            FROM report_inv_his
            WHERE etl_dt = :etl_dt
            ORDER BY (
                CASE `记账品种`
                    WHEN '企业债券' THEN 1
                    WHEN '国家债券' THEN 2
                    WHEN '地方政府债' THEN 3
                    WHEN '政策性金融债券' THEN 4
                    WHEN '金融债券' THEN 5
                    WHEN '债券合计' THEN 6
                    WHEN '同业存单' THEN 7
                    WHEN '债券基金' THEN 8
                    WHEN '其他投资合计' THEN 9
                    WHEN '合计' THEN 99
                    ELSE 50
                END
            ), `金融资产分类`
            """,
            {"etl_dt": target_dt},
        )
        return build_envelope(
            source="rugao_mysql",
            as_of_date=target_dt,
            caliber=CALIBER_FORMULAS["visible"],
            units={k: UNIT_DICTIONARY[k] for k in ("券面金额", "投资余额", "市值", "公允价值变动", "浮动盈亏", "加权利率", "加权久期")},
            summary={"row_count": len(rows)},
            rows=rows,
        )

    # ---------------------------------------------------------------- 4. 投资收益查询
    def query_investment_income(
        self,
        *,
        year: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        group_by: str | None = None,
        secid: str | None = None,
        secsubtype: str | None = None,
        abstract: str | None = None,
        acctype: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        self._require_rugao()
        target_year = (year or self._latest_date()[:4]).strip()
        if not (len(target_year) == 4 and target_year.isdigit()):
            raise ValueError(f"year 必须为 4 位年份，收到: {target_year!r}")
        if group_by and group_by not in INCOME_GROUP_BY_MAP:
            raise ValueError(f"不支持的 group_by={group_by!r}，允许值: {', '.join(INCOME_GROUP_BY_MAP.keys())}")
        s_dt = validate_date(start_date, "start_date") if start_date else f"{target_year}-01-01"
        e_dt = validate_date(end_date, "end_date") if end_date else f"{target_year}-12-31"
        safe_limit = max(1, min(self.max_rows, int(limit)))
        safe_offset = max(0, int(offset))
        warnings = [BOUNDARY_WARNINGS["B1"], BOUNDARY_WARNINGS["B2"]]

        if self.mock_mode:
            rows = [r for r in _MOCK_INCOME_ROWS if s_dt <= r["accountdate"] <= e_dt]
            if secid:
                rows = [r for r in rows if r["secid"] == secid]
            if secsubtype:
                rows = [r for r in rows if r["secsubtype"] == secsubtype]
            if abstract:
                rows = [r for r in rows if r["abstract"] == abstract]
            if acctype:
                rows = [r for r in rows if r["acctype"] == acctype]
            manual_cnt = sum(1 for r in rows if r.get("remark") == "计税填报")
            if group_by:
                key_fn = {
                    "摘要": lambda x: x["abstract"],
                    "种类": lambda x: x["secsubtype"],
                    "账户类型": lambda x: x["acctype"],
                    "月份": lambda x: x["accountdate"][:7],
                    "债券": lambda x: f"{x['secid']} {x['secname']}",
                }[group_by]
                grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
                for r in rows:
                    grouped[key_fn(r)].append(r)
                out = [
                    {
                        group_by: k,
                        "笔数": len(g),
                        "利息收入": round(sum(float(x.get("income") or 0) for x in g), 2),
                        "处置收益": round(sum(float(x.get("income1") or 0) for x in g), 2),
                        "合计收益": round(sum(float(x.get("income") or 0) + float(x.get("income1") or 0) for x in g), 2),
                    }
                    for k, g in grouped.items()
                ]
                return build_envelope(
                    source="mock_rugao_mysql",
                    as_of_date=_MOCK_DATE,
                    units={"利息收入": UNIT_DICTIONARY["利息收入"], "处置收益": UNIT_DICTIONARY["处置收益"]},
                    warnings=warnings,
                    summary={"year": target_year, "range": [s_dt, e_dt], "group_by": group_by, "manual_tax_rows": manual_cnt},
                    rows=out,
                )
            paged = rows[safe_offset:safe_offset + safe_limit]
            return build_envelope(
                source="mock_rugao_mysql",
                as_of_date=_MOCK_DATE,
                units={"利息收入": UNIT_DICTIONARY["利息收入"], "处置收益": UNIT_DICTIONARY["处置收益"]},
                warnings=warnings,
                summary={"year": target_year, "range": [s_dt, e_dt], "total_matched": len(rows), "manual_tax_rows": manual_cnt, "returned": len(paged)},
                rows=paged,
            )

        where = ["accountdate BETWEEN :s_dt AND :e_dt", "remark IN (:year, '计税填报', '初始化')"]
        params: dict[str, Any] = {"s_dt": s_dt, "e_dt": e_dt, "year": target_year}
        if secid:
            where.append("secid = :secid")
            params["secid"] = secid.strip()
        if secsubtype:
            where.append("secsubtype = :secsubtype")
            params["secsubtype"] = secsubtype.strip()
        if abstract:
            where.append("abstract = :abstract")
            params["abstract"] = abstract.strip()
        if acctype:
            where.append("acctype = :acctype")
            params["acctype"] = acctype.strip()
        where_sql = " AND ".join(where)

        if group_by:
            col_expr = INCOME_GROUP_BY_MAP[group_by]
            sql = f"""
                SELECT
                    {col_expr} AS `{group_by}`,
                    COUNT(1) AS 笔数,
                    ROUND(SUM(COALESCE(income, 0)), 2) AS 利息收入,
                    ROUND(SUM(COALESCE(income1, 0)), 2) AS 处置收益,
                    ROUND(SUM(COALESCE(income, 0) + COALESCE(income1, 0)), 2) AS 合计收益
                FROM inv_detail
                WHERE {where_sql}
                GROUP BY {col_expr}
                ORDER BY 合计收益 DESC
            """
            rows = self._fetchall(sql, params)
            return build_envelope(
                source="rugao_mysql",
                as_of_date=e_dt,
                units={"利息收入": UNIT_DICTIONARY["利息收入"], "处置收益": UNIT_DICTIONARY["处置收益"]},
                warnings=warnings,
                summary={"year": target_year, "range": [s_dt, e_dt], "group_by": group_by, "group_count": len(rows)},
                rows=rows,
            )

        total_rows = int(self._fetchall(f"SELECT COUNT(1) AS cnt FROM inv_detail WHERE {where_sql}", params)[0]["cnt"])
        params["limit_val"] = safe_limit
        params["offset_val"] = safe_offset
        rows = self._fetchall(
            f"""
            SELECT accountdate AS 交易日期, secid AS 代码, secname AS 债券名称,
                   secsubtype AS 种类, abstract AS 摘要, income AS 利息收入,
                   income1 AS 处置收益, acctype AS 账户类型, remark AS 备注来源
            FROM inv_detail
            WHERE {where_sql}
            ORDER BY accountdate DESC, abstract
            LIMIT :limit_val OFFSET :offset_val
            """,
            params,
        )
        return build_envelope(
            source="rugao_mysql",
            as_of_date=e_dt,
            units={"利息收入": UNIT_DICTIONARY["利息收入"], "处置收益": UNIT_DICTIONARY["处置收益"]},
            warnings=warnings,
            summary={"year": target_year, "range": [s_dt, e_dt], "total_matched": total_rows, "returned": len(rows), "offset": safe_offset, "limit": safe_limit},
            rows=rows,
        )

    # ---------------------------------------------------------------- 5. 交易台账与人员汇总
    def query_trade_ledger(
        self,
        *,
        view: str = "summary",
        etl_dt: str | None = None,
        trader: str | None = None,
        secid: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        self._require_rugao()
        view_l = (view or "summary").strip().lower()
        if view_l not in ("summary", "detail"):
            raise ValueError("view 必须为 'summary'（人员业绩汇总）或 'detail'（买卖配对流水）")
        target_dt = validate_date(etl_dt, "etl_dt") if etl_dt else self._latest_date()
        year_start = f"{target_dt[:4]}-01-01"
        safe_limit = max(1, min(self.max_rows, int(limit)))
        safe_offset = max(0, int(offset))
        units = {
            "买入金额_万元": UNIT_DICTIONARY["买入金额"],
            "卖出金额_万元": UNIT_DICTIONARY["卖出金额"],
            "资本利得_元": UNIT_DICTIONARY["资本利得"],
            "浮盈_元": UNIT_DICTIONARY["浮动盈亏"],
            "持仓_万元": UNIT_DICTIONARY["持仓"],
        }

        if self.mock_mode:
            if view_l == "summary":
                rows = list(_MOCK_TRADE_SUMMARY)
                if trader:
                    rows = [r for r in rows if r["姓名"] == trader.replace(" ", "")]
                return build_envelope(
                    source="mock_rugao_mysql",
                    as_of_date=target_dt,
                    units=units,
                    summary={"view": "summary", "year": target_dt[:4], "trader_count": len(rows)},
                    rows=rows,
                )
            rows = list(_MOCK_TRADE_DETAILS)
            if trader:
                rows = [r for r in rows if r["trader"] == trader.replace(" ", "")]
            if secid:
                rows = [r for r in rows if r["b_secid"] == secid]
            return build_envelope(
                source="mock_rugao_mysql",
                as_of_date=target_dt,
                units=units,
                summary={"view": "detail", "year": target_dt[:4], "total_matched": len(rows), "returned": len(rows)},
                rows=rows[safe_offset:safe_offset + safe_limit],
            )

        if view_l == "summary":
            rows = self._fetchall(SQL_TRADE_LEDGER_SUMMARY, {"year_start": year_start, "etl_dt": target_dt})
            configured_traders = self.trader_list
            if configured_traders:
                order_idx = {name.replace(" ", ""): idx for idx, name in enumerate(configured_traders)}
                rows = [r for r in rows if str(r.get("姓名") or "").replace(" ", "") in order_idx]
                rows.sort(key=lambda r: order_idx.get(str(r.get("姓名") or "").replace(" ", ""), 999))
            if trader:
                t_clean = trader.replace(" ", "").strip()
                rows = [r for r in rows if str(r.get("姓名") or "").replace(" ", "") == t_clean]
            return build_envelope(
                source="rugao_mysql",
                as_of_date=target_dt,
                units=units,
                summary={"view": "summary", "year": target_dt[:4], "trader_count": len(rows)},
                rows=rows,
            )

        filters = ["1=1"]
        params: dict[str, Any] = {"year_start": year_start, "etl_dt": target_dt, "limit_val": safe_limit, "offset_val": safe_offset}
        if trader:
            filters.append("REPLACE(trader, ' ', '') = :trader")
            params["trader"] = trader.replace(" ", "").strip()
        if secid:
            filters.append("b_secid = :secid")
            params["secid"] = secid.strip()
        filter_sql = " AND ".join(filters)
        detail_sql = SQL_TRADE_LEDGER_CTE + f"""
            SELECT b_sq, b_dealdate, b_prinamt AS 买入金额_万元, b_secid AS 债券代码, b_secname AS 债券简称,
                   b_myield AS 买入收益率, b_cprice AS 买入净价, b_remark_sub AS 买入心得,
                   s_sq, s_dealdate, s_prinamt AS 卖出金额_万元, s_myield AS 卖出收益率,
                   s_cprice AS 卖出净价, s_remark_sub AS 卖出心得, trader AS 人员, capital_gain AS 资本利得_元
            FROM querysets
            WHERE {filter_sql}
            ORDER BY b_sq DESC
            LIMIT :limit_val OFFSET :offset_val
        """
        rows = self._fetchall(detail_sql, params)
        return build_envelope(
            source="rugao_mysql",
            as_of_date=target_dt,
            units=units,
            summary={"view": "detail", "year": target_dt[:4], "returned": len(rows), "offset": safe_offset, "limit": safe_limit},
            rows=rows,
        )

    # ---------------------------------------------------------------- 6. 单券全生命周期溯源
    def trace_bond_lifecycle(self, *, secid: str | None = None, tradeid: str | None = None, etl_dt: str | None = None) -> dict[str, Any]:
        self._require_rugao()
        clean_sec = (secid or "").strip()
        clean_tid = (tradeid or "").strip()
        if not clean_sec and not clean_tid:
            raise ValueError("secid（债券代码）与 tradeid（业务编码）至少需提供一个")
        target_dt = validate_date(etl_dt, "etl_dt") if etl_dt else self._latest_date()

        if self.mock_mode:
            pos = [r for r in _MOCK_BALANCE_ROWS if (clean_sec and r["资产编码"] == clean_sec) or (clean_tid and r["业务编码"] == clean_tid)]
            entries = [
                {"accountdate": "2026-11-10", "busiseqno": "SQ320682202611100003", "businessid": "SQ320682202606180008", "flag": "0", "status_label": "正常", "tradename": "债券投资/债券卖出", "secid": clean_sec or "240210", "kmname": "其他债权投资利息收入", "dr": 0.0, "cr": 612000.0},
                {"accountdate": "2026-11-10", "busiseqno": "SQ320682202611100002", "businessid": "SQ320682202606180008", "flag": "2", "status_label": "被抹账(不计入收益)", "tradename": "债券投资/债券卖出", "secid": clean_sec or "240210", "kmname": "其他债权投资利息收入", "dr": 0.0, "cr": 612000.0},
            ]
            return build_envelope(
                source="mock_rugao_mysql",
                as_of_date=target_dt,
                summary={
                    "secid": clean_sec or (pos[0]["资产编码"] if pos else None),
                    "tradeid": clean_tid or (pos[0]["业务编码"] if pos else None),
                    "positions_count": len(pos),
                    "trades_count": 1,
                    "sell_pairs_count": 1,
                    "entries_count": len(entries),
                    "reversed_entries_count": 1,
                    "accruals_count": 1,
                },
                data={
                    "positions": pos,
                    "trades": _MOCK_TRADE_DETAILS,
                    "sell_pairs": [{"reqid": "SQ320682202611100003", "tradeid": "SQ320682202606180008", "dealdate": "2026-11-10", "sellamt": 10000.0, "profit_amt": 1850000.0}],
                    "entries": entries,
                    "accruals": [{"etl_dt": "2026-10-31", "tradeid": "SQ320682202606180008", "secid": clean_sec or "240210", "income": 395000.0, "endamoamt": 201800000.0}],
                },
            )

        cond_pos = []
        params: dict[str, Any] = {"etl_dt": target_dt}
        if clean_sec:
            cond_pos.append("secid = :secid")
            params["secid"] = clean_sec
        if clean_tid:
            cond_pos.append("tradeid = :tradeid")
            params["tradeid"] = clean_tid
        pos_where = " AND ".join(cond_pos)

        positions = self._fetchall(
            f"""
            SELECT etl_dt, tradeid, secid, secname, investtypename, secsubtype,
                   oprinamt2, amoamt, accvalue, remainamt, marketvalue, floatingprofit,
                   paperir, myield, duration, clrdate, mdate
            FROM new_ticm_bond_position
            WHERE etl_dt = :etl_dt AND {pos_where}
            LIMIT 50
            """,
            params,
        )
        t_cond = []
        if clean_sec:
            t_cond.append("secid = :secid")
        if clean_tid:
            t_cond.append("reqid = :tradeid")
        trades = self._fetchall(
            f"""
            SELECT seqid, reqid, secid, secname, psname, dealdate, reqdate,
                   prinamt, cprice, myield, rtranname, remark
            FROM new_ticm_bond_trade
            WHERE {' AND '.join(t_cond)}
            ORDER BY dealdate DESC
            LIMIT 50
            """,
            params,
        )
        sp_cond = []
        if clean_sec:
            sp_cond.append("secid = :secid")
        if clean_tid:
            sp_cond.append("(tradeid = :tradeid OR reqid = :tradeid)")
        sell_pairs = self._fetchall(
            f"""
            SELECT seqid, reqid, tradeid, dealdate, clrdateStr, secid, secname,
                   sellamt, valueamt, profit_amt, investtype
            FROM new_ticm_bond_sell_pair
            WHERE {' AND '.join(sp_cond)}
            ORDER BY dealdate DESC
            LIMIT 50
            """,
            params,
        )
        e_cond = []
        if clean_sec:
            e_cond.append("secid = :secid")
        if clean_tid:
            e_cond.append("(businessid = :tradeid OR busiseqno = :tradeid)")
        entries = self._fetchall(
            f"""
            SELECT accountdate, busiseqno, businessid, flag,
                   CASE WHEN flag = '2' THEN '被抹账(不计入收益)' ELSE '正常' END AS status_label,
                   tradename, secid, secname, km, kmname, dr, cr, remark
            FROM new_ticm_entry
            WHERE {' AND '.join(e_cond)}
            ORDER BY accountdate DESC, source_row_no ASC
            LIMIT 80
            """,
            params,
        )
        accruals = self._fetchall(
            f"""
            SELECT etl_dt, tradeid, secid, secname, investtypename, prinamt,
                   intamt, income, endamoamt, intamoamt, jzjdname
            FROM new_ticm_accrual
            WHERE {pos_where}
            ORDER BY etl_dt DESC
            LIMIT 24
            """,
            params,
        )
        reversed_cnt = sum(1 for e in entries if str(e.get("flag")) == "2")
        return build_envelope(
            source="rugao_mysql",
            as_of_date=target_dt,
            summary={
                "secid": clean_sec or (positions[0]["secid"] if positions else None),
                "tradeid": clean_tid or (positions[0]["tradeid"] if positions else None),
                "positions_count": len(positions),
                "trades_count": len(trades),
                "sell_pairs_count": len(sell_pairs),
                "entries_count": len(entries),
                "reversed_entries_count": reversed_cnt,
                "accruals_count": len(accruals),
            },
            data={
                "positions": positions,
                "trades": trades,
                "sell_pairs": sell_pairs,
                "entries": entries,
                "accruals": accruals,
            },
        )
