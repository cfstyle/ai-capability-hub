# -*- coding: utf-8 -*-
"""TICM 业务口径字典、单位说明、边界提示与统一响应信封。

所有 SQL 均采用 SQLAlchemy 命名绑定参数（:param），严禁字符串拼接用户输入。
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

HISTORICAL_INCOME_CUTOFF = "2026-11-08"

UNIT_DICTIONARY: dict[str, str] = {
    "券面金额": "元（债券投资明细表/report_inv_his 落库为元；原表 oprinamt/valueamt 为万元，oprinamt2 为元）",
    "投资余额": "元",
    "市值": "元（report_inv_his 已按 round(marketvalue*10000, 2) 换算为元；L2 表 new_ticm_bond_position.marketvalue 为万元）",
    "公允价值变动": "元",
    "浮动盈亏": "元",
    "应收未收利息": "元",
    "发行价总额（万元）": "万元",
    "名义利率(%)": "%（百分数，如 2.45 表示 2.45%）",
    "实际利率(%)": "%（百分数）",
    "加权利率": "%（按投资余额加权的实际利率）",
    "久期": "年",
    "加权久期": "年（按投资余额加权）",
    "估值净价": "元/百元面值",
    "净价": "元/百元面值",
    "利息收入": "元",
    "处置收益": "元",
    "资本利得": "元（new_ticm_bond_sell_pair.profit_amt）",
    "买入金额": "万元（new_ticm_bond_trade.prinamt）",
    "卖出金额": "万元（new_ticm_bond_sell_pair.sellamt）",
    "持仓": "万元（report_inv_his 券面金额 / 10000）",
}

CALIBER_FORMULAS: dict[str, dict[str, str]] = {
    "visible": {
        "name": "可见报表口径（投资余额表主口径）",
        "source": "report_inv_his（实时聚合）",
        "floating_profit_formula": "浮动盈亏 = 市值（元） - 投资余额 + 公允价值变动",
        "note": "与每日推送《投资余额表》Excel 可见「明细」及「汇总」页完全一致。",
    },
    "template": {
        "name": "辅助模板/共享汇总口径",
        "source": "report_summary",
        "floating_profit_formula": "浮动盈亏 = 市值（元） - 摊余成本（取自 new_ticm_bond_position.floatingprofit）",
        "note": "因成本与减值准备口径差异，与 visible 口径存在固定口径差（如 2026-11-08/11-12 差额 5,639,905.68 元），严禁混用。",
    },
}

BOUNDARY_WARNINGS: dict[str, str] = {
    "B1": "B1 边界：其他投资公允价值变动（旧 inv_fair）尚未迁移至新 TICM，切换后若发生相关业务仅查旧表可能漏计，0 条不代表无业务。",
    "B2": "B2 边界：债券基金付息/兑付在 2026-11-08 前取自旧表，切换后虽已接入 new_ticm_entry（债券基金分红），新发生基金兑付/付息仍建议交叉核对。",
    "B3": "B3 边界：下午跑批时原厂 TICM 限制无法查当天其他投资明细，系统会生成临时报表并将 other_dt 回退至最近 7 天可用快照，次晨补跑正式日终版。",
}

MODULE_LABELS: dict[str, str] = {
    "bond_trade": "债券交易",
    "voucher": "记账凭证",
    "ledger": "科目明细账",
    "bond_invest": "债券投资明细表",
    "other_invest": "其他投资明细表",
    "bond_sell_detail": "债券卖出明细",
    "accrual": "债券计提摊销",
    "valuation": "债券公允价值变动",
}

# 白名单枚举（用于严格防注入）
BALANCE_GROUP_BY_MAP: dict[str, str] = {
    "金融资产分类": "`金融资产分类`",
    "记账品种": "`记账品种`",
    "人员": "COALESCE(NULLIF(TRIM(`人员`), ''), '未归属')",
    "主体评级": "COALESCE(NULLIF(TRIM(`主体评级`), ''), '无评级')",
    "发行人名称": "COALESCE(NULLIF(TRIM(`发行人名称`), ''), '未知发行人')",
    "资产编码": "`资产编码`",
}

INCOME_GROUP_BY_MAP: dict[str, str] = {
    "摘要": "COALESCE(NULLIF(TRIM(abstract), ''), '未分类')",
    "种类": "COALESCE(NULLIF(TRIM(secsubtype), ''), '未分类')",
    "账户类型": "COALESCE(NULLIF(TRIM(acctype), ''), '未分类')",
    "月份": "LEFT(accountdate, 7)",
    "债券": "CONCAT(COALESCE(secid, ''), ' ', COALESCE(secname, ''))",
}

UNITS_AND_FORMULAS_MARKDOWN = """# TICM 资金业务口径与单位说明

## 1. 两套浮盈公式（严禁混用）
- **可见报表口径 (`caliber="visible"`)**：来源于 `report_inv_his` 聚合，对齐《投资余额表》Excel 可见页。
  - 公式：`浮动盈亏 = 市值（元） - 投资余额 + 公允价值变动`
- **辅助模板口径 (`caliber="template"`)**：来源于 `report_summary`，对齐原厂 `new_ticm_bond_position.floatingprofit`。
  - 公式：`浮动盈亏 = 市值（元） - 摊余成本`
  - 已知核对差异：2026-11-08 与 2026-11-12 两日差额均为 `5,639,905.68` 元（成本/减值准备口径差异）。

## 2. 关键字段单位
- **元**：`report_inv_his` 中的券面金额、投资余额、市值、公允价值变动、浮动盈亏、应收未收利息；`inv_detail` 中的利息收入、处置收益；`new_ticm_bond_sell_pair.profit_amt`（资本利得）。
- **万元**：`new_ticm_bond_position.marketvalue`、`oprinamt`、`valueamt`、`issueamt`；`new_ticm_bond_trade.prinamt`；`new_ticm_bond_sell_pair.sellamt`。
- **%**：`名义利率(%)`、`实际利率(%)`、`加权利率`（已为百分数，如 `2.45` 表示 `2.45%`）。
- **年**：`久期`、`加权久期`。
- **元/百元面值**：`估值净价`、`净价`、`全价`。

## 3. 已知运营与覆盖边界（B1–B3）
- **B1**：其他投资公允价值变动（旧 `inv_fair`）未迁移至新系统，0 条不代表无业务。
- **B2**：债券基金付息/兑付在 `2026-11-08` 切换后的新发生项仍需实测交叉核对。
- **B3**：下午临时报表无法查当天其他投资，`other_dt` 会回退至最近 7 天可用快照，次晨补跑正式版。
"""

# ---------------------------------------------------------------- 参数化 SQL 模板

SQL_TRADE_LEDGER_CTE = """
WITH querysets AS (
    SELECT
        a.b_sq, a.b_dealdate, a.b_prinamt, a.b_secid, a.b_secname,
        a.b_myield, a.b_cprice, a.b_remark_sub,
        c.s_sq, c.s_dealdate, b.sellamt AS s_prinamt,
        c.s_myield, c.s_cprice, c.s_remark_sub,
        COALESCE(u.user, n.user) AS trader,
        b.profit_amt AS capital_gain
    FROM (
        SELECT
            reqid AS b_sq, etl_dt AS b_dealdate, prinamt AS b_prinamt,
            secid AS b_secid, secname AS b_secname, myield AS b_myield,
            cprice AS b_cprice,
            IF(LOCATE(' ', remark) > 0, SUBSTRING_INDEX(remark, ' ', -1), '') AS b_remark_sub
        FROM new_ticm_bond_trade
        WHERE reqdate BETWEEN :year_start AND :etl_dt AND psname = '买入'
    ) a
    LEFT JOIN (
        SELECT tradeid AS b_sq, reqid AS s_sq, sellamt, profit_amt
        FROM new_ticm_bond_sell_pair
        WHERE dealdate BETWEEN :year_start AND :etl_dt
    ) b ON a.b_sq = b.b_sq
    LEFT JOIN (
        SELECT
            reqid AS s_sq, etl_dt AS s_dealdate, prinamt AS s_prinamt,
            secid AS s_secid, secname AS s_secname, myield AS s_myield,
            cprice AS s_cprice,
            IF(LOCATE(' ', remark) > 0, SUBSTRING_INDEX(remark, ' ', -1), '') AS s_remark_sub
        FROM new_ticm_bond_trade
        WHERE reqdate BETWEEN :year_start AND :etl_dt AND psname = '卖出'
    ) c ON b.s_sq = c.s_sq
    LEFT JOIN (
        SELECT
            reqid AS tradeid,
            MAX(TRIM(SUBSTRING(remark, 1, LOCATE('买入', remark) - 1))) AS user
        FROM new_ticm_bond_trade
        WHERE psname = '买入' AND LOCATE('买入', remark) > 1
        GROUP BY reqid
    ) n ON a.b_sq = n.tradeid
    LEFT JOIN (
        SELECT u0.tradeid, MAX(u0.user) AS user
        FROM inv_user u0
        WHERE NOT (
            COALESCE(u0.remark, '') = '跑批' AND EXISTS (
                SELECT 1 FROM new_ticm_bond_trade t
                WHERE t.reqid = u0.tradeid AND t.psname = '买入'
                  AND u0.user = t.rtranname
                  AND (
                      COALESCE(LENGTH(SUBSTRING(t.remark, 1, LOCATE('买入', t.remark) - 1)), 0) = 0
                      OR SUBSTRING(t.remark, 1, LOCATE('买入', t.remark) - 1) = '分销'
                  )
            )
        )
        GROUP BY u0.tradeid
    ) u ON a.b_sq = u.tradeid
    WHERE COALESCE(u.user, n.user) IS NOT NULL
      AND COALESCE(u.user, n.user) NOT IN ('分销')
)
"""

SQL_TRADE_LEDGER_SUMMARY = SQL_TRADE_LEDGER_CTE + """
SELECT
    uu.username AS 人员,
    uu.username AS 姓名,
    COALESCE(aa.buy_count, 0) AS 买入笔数,
    COALESCE(aa.buy_amt, 0) AS 买入金额_万元,
    COALESCE(bb.sell_count, 0) AS 卖出笔数,
    COALESCE(bb.sell_amt, 0) AS 卖出金额_万元,
    COALESCE(bb.capital_gain, 0) AS 资本利得_元,
    COALESCE(cc.floating_profit, 0) AS 浮盈_元,
    COALESCE(cc.position_wan, 0) AS 持仓_万元,
    (COALESCE(bb.capital_gain, 0) + COALESCE(cc.floating_profit, 0)) AS 合计_元
FROM (
    SELECT DISTINCT trader AS username
    FROM querysets
    WHERE trader IS NOT NULL AND trader <> ''
    UNION
    SELECT DISTINCT `人员` AS username
    FROM report_inv_his
    WHERE etl_dt = :etl_dt AND `人员` IS NOT NULL AND `人员` <> ''
) uu
LEFT JOIN (
    SELECT trader, COUNT(1) AS buy_count, SUM(b_prinamt) AS buy_amt
    FROM (SELECT b_sq, b_prinamt, trader FROM querysets GROUP BY b_sq, b_prinamt, trader) t
    GROUP BY trader
) aa ON uu.username = aa.trader
LEFT JOIN (
    SELECT trader, COUNT(DISTINCT s_sq) AS sell_count,
           SUM(s_prinamt) AS sell_amt, SUM(capital_gain) AS capital_gain
    FROM (
        SELECT b_sq, s_sq, s_prinamt, capital_gain, trader
        FROM querysets WHERE s_sq IS NOT NULL
        GROUP BY b_sq, s_sq, s_prinamt, capital_gain, trader
    ) t
    GROUP BY trader
) bb ON uu.username = bb.trader
LEFT JOIN (
    SELECT `人员` AS trader, SUM(`浮动盈亏`) AS floating_profit,
           ROUND(SUM(`券面金额`) / 10000, 2) AS position_wan
    FROM report_inv_his
    WHERE etl_dt = :etl_dt
    GROUP BY `人员`
) cc ON uu.username = cc.trader
ORDER BY 合计_元 DESC, uu.username ASC
"""


def validate_date(value: str | date | datetime, field_name: str = "date") -> str:
    """严格校验并规范化为 YYYY-MM-DD，拒绝任何非标准日期输入。"""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    raw = str(value or "").strip()
    if len(raw) != 10:
        raise ValueError(f"{field_name} 必须为 YYYY-MM-DD 格式，收到: {raw!r}")
    return date.fromisoformat(raw).isoformat()


def to_json_safe(obj: Any) -> Any:
    """递归将 Decimal / date / datetime 转为可 JSON 序列化基础类型。"""
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {str(k): to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_json_safe(v) for v in obj]
    return obj


def build_envelope(
    *,
    success: bool = True,
    source: str,
    as_of_date: str | None = None,
    caliber: dict[str, Any] | None = None,
    units: dict[str, str] | None = None,
    warnings: list[str] | None = None,
    summary: dict[str, Any] | None = None,
    rows: list[dict[str, Any]] | None = None,
    data: Any = None,
    error: str | None = None,
    error_code: str | None = None,
) -> dict[str, Any]:
    """统一响应信封：元信息与汇总永远置于 rows 明细之前，防上下文截断丢结论。"""
    payload: dict[str, Any] = {
        "ok": success,
        "success": success,
        "source": source,
    }
    if as_of_date:
        payload["as_of_date"] = as_of_date
    if caliber:
        payload["caliber"] = caliber
    if units:
        payload["units"] = units
    if warnings:
        payload["warnings"] = warnings
    if summary is not None:
        payload["summary"] = to_json_safe(summary)
    if data is not None:
        payload["data"] = to_json_safe(data)
    if rows is not None:
        payload["rows"] = to_json_safe(rows)
    if error:
        payload["error"] = error
    if error_code:
        payload["error_code"] = error_code
    return payload
