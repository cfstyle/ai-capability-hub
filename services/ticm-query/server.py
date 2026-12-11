# -*- coding: utf-8 -*-
"""TICM 金融市场资金业务 MCP 服务入口（ACH 标准 Streamable HTTP + /healthz）。"""
from __future__ import annotations

import json
import logging
import os
from typing import Any

try:
    from mcp.server.mcpserver import Context, MCPServer
except ModuleNotFoundError as exc:
    if exc.name != "mcp.server.mcpserver":
        raise
    MCPServer = None
    try:
        from mcp.server.fastmcp import Context, FastMCP
    except ModuleNotFoundError:
        from fastmcp import Context, FastMCP

from starlette.requests import Request
from starlette.responses import JSONResponse

SERVICE_VERSION = "1.2.2"

from bond_import import (
    BondImportLedger,
    prepare_bond_deal_import_flow,
    submit_bond_deal_import_flow,
)
from calibers import (
    UNITS_AND_FORMULAS_MARKDOWN,
    build_envelope,
    validate_date,
)
from db import TICMRepository, _parse_bool
from ticm_live import LiveTICMClient, MODULES, TICMError, resolve_ticm_credentials

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
LOG = logging.getLogger("ticm_query.server")


def _get_hub_user_id() -> str:
    try:
        from fastmcp.server.dependencies import get_http_headers

        headers = get_http_headers() or {}
        uid = headers.get("x-hub-user-id") or headers.get("X-Hub-User-Id")
        if uid and str(uid).strip():
            return str(uid).strip()
    except Exception:
        pass
    return "anonymous"


if MCPServer is not None:
    mcp = MCPServer("ticm-query")
else:
    mcp = FastMCP(
        name="ticm-query",
        instructions=(
            "省联社统一版 TICM 金融市场资金业务只读查询服务。"
            "支持本行 MySQL 固化口径（投资余额表、visible/template 两套浮盈汇总、投资收益明细、交易台账、单券溯源、批次新鲜度）"
            "及原厂 TICM 实时穿透查询。回答金额与浮盈时务必注明单位与口径。"
        ),
    )

_repo = TICMRepository()
_live = LiveTICMClient()
_ledger = BondImportLedger()


def _live_enabled() -> bool:
    return _parse_bool(os.getenv("ENABLE_LIVE_TICM"), False)


def _dumps(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)


def _handle_error(source: str, exc: Exception) -> str:
    code = getattr(exc, "error_code", type(exc).__name__)
    LOG.warning("tool_error user=%s source=%s code=%s msg=%s", _get_hub_user_id(), source, code, str(exc))
    return _dumps(build_envelope(success=False, source=source, error=str(exc), error_code=str(code)))


# ---------------------------------------------------------------- MCP Resources
@mcp.resource("ticm://calibers/units-and-formulas")
def resource_units_and_formulas() -> str:
    """TICM 字段单位、两套浮盈公式与 B1–B3 边界说明。"""
    return UNITS_AND_FORMULAS_MARKDOWN


@mcp.resource("ticm://calibers/active-profile")
def resource_active_profile() -> str:
    """声明当前服务运行模式、数据源配置与实时穿透开关状态。"""
    return _dumps({
        "service_id": "ticm-query",
        "version": SERVICE_VERSION,
        "profile": _repo.profile,
        "mock_mode": _repo.mock_mode,
        "db_configured": _repo.db_configured,
        "live_ticm_enabled": _live_enabled(),
        "live_ticm_config": _live.config_summary(),
    })


# ---------------------------------------------------------------- 1~6: 本行固化口径工具
@mcp.tool()
def check_data_freshness(business_date: str = "") -> str:
    """检查指定日期（留空查最新可用日）的 8 个 TICM 采集模块状态与三张快照表最新日期，识别是否为下午临时报表（B3 边界）。

    Args:
        business_date: 可选业务日期 YYYY-MM-DD；留空自动取最新可用快照日。
    """
    LOG.info("check_data_freshness user=%s date=%s", _get_hub_user_id(), business_date or "latest")
    try:
        return _dumps(_repo.check_data_freshness(business_date or None))
    except Exception as exc:
        return _handle_error("rugao_mysql", exc)


@mcp.tool()
def query_bond_balance(
    etl_dt: str = "",
    group_by: str = "",
    asset_class: str = "",
    secsubtype: str = "",
    trader: str = "",
    rating: str = "",
    issuer_keyword: str = "",
    secid: str = "",
    limit: int = 50,
    offset: int = 0,
    user_question: str = "",
) -> str:
    """查询债券与其他投资余额表（report_inv_his）。推荐优先传 group_by 做服务端汇总，明细查询自动分页。

    Args:
        etl_dt: 报表日期 YYYY-MM-DD；留空查最新快照日。
        group_by: 可选分组维度：金融资产分类 / 记账品种 / 人员 / 主体评级 / 发行人名称 / 资产编码。
        asset_class: 可选筛选金融资产分类（债权投资 / 其他债权投资 / 交易性）。
        secsubtype: 可选筛选记账品种（国家债券 / 地方政府债 / 政策性金融债券 / 金融债券 / 企业债券 / 同业存单 / 债券基金）。
        trader: 可选筛选归属人员（如 交易员甲、交易员乙）。
        rating: 可选筛选主体评级（如 AAA）。
        issuer_keyword: 可选发行人名称模糊关键词。
        secid: 可选债券/资产代码精确筛选。
        limit: 明细分页上限（1~100，默认 50）。
        offset: 明细分页偏移量（默认 0）。
        user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。
    """
    LOG.info("query_bond_balance user=%s dt=%s group_by=%s", _get_hub_user_id(), etl_dt or "latest", group_by)
    try:
        return _dumps(
            _repo.query_bond_balance(
                etl_dt=etl_dt or None,
                group_by=group_by or None,
                asset_class=asset_class or None,
                secsubtype=secsubtype or None,
                trader=trader or None,
                rating=rating or None,
                issuer_keyword=issuer_keyword or None,
                secid=secid or None,
                limit=limit,
                offset=offset,
            )
        )
    except Exception as exc:
        return _handle_error("rugao_mysql", exc)


@mcp.tool()
def query_balance_summary(caliber: str = "visible", etl_dt: str = "", user_question: str = "") -> str:
    """查询按记账品种与金融资产分类的余额汇总表，强制区分 visible 与 template 两套浮盈公式。

    Args:
        caliber: 必填口径开关：visible（可见报表口径：市值-投资余额+公允价值变动）或 template（辅助模板口径：市值-摊余成本）。
        etl_dt: 报表日期 YYYY-MM-DD；留空查最新快照日。
        user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。
    """
    LOG.info("query_balance_summary user=%s caliber=%s dt=%s", _get_hub_user_id(), caliber, etl_dt or "latest")
    try:
        return _dumps(_repo.query_balance_summary(caliber=caliber, etl_dt=etl_dt or None))
    except Exception as exc:
        return _handle_error("rugao_mysql", exc)


@mcp.tool()
def query_investment_income(
    year: str = "",
    start_date: str = "",
    end_date: str = "",
    group_by: str = "",
    secid: str = "",
    secsubtype: str = "",
    abstract: str = "",
    acctype: str = "",
    limit: int = 50,
    offset: int = 0,
    user_question: str = "",
) -> str:
    """查询年度投资收益明细与分类汇总（inv_detail，已透明衔接 2026-11-08 切换前后数据并保留人工计税填报行）。

    Args:
        year: 4 位年份（如 2026）；留空默认取最新快照年份。
        start_date: 可选开始日期 YYYY-MM-DD。
        end_date: 可选截止日期 YYYY-MM-DD。
        group_by: 可选汇总维度：摘要 / 种类 / 账户类型 / 月份 / 债券。
        secid: 可选债券代码。
        secsubtype: 可选种类（如 国家债券、政策性金融债券、债券基金）。
        abstract: 可选摘要（卖出 / 付息 / 兑付 / 提前还本 / 计息 / 公允价值变动损益转入 / 计税）。
        acctype: 可选账户类型（债权投资 / 其他债权投资 / 交易性）。
        limit: 明细分页上限（1~100）。
        offset: 明细分页偏移量。
        user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。
    """
    LOG.info("query_investment_income user=%s year=%s group_by=%s", _get_hub_user_id(), year or "latest", group_by)
    try:
        return _dumps(
            _repo.query_investment_income(
                year=year or None,
                start_date=start_date or None,
                end_date=end_date or None,
                group_by=group_by or None,
                secid=secid or None,
                secsubtype=secsubtype or None,
                abstract=abstract or None,
                acctype=acctype or None,
                limit=limit,
                offset=offset,
            )
        )
    except Exception as exc:
        return _handle_error("rugao_mysql", exc)


@mcp.tool()
def query_trade_ledger(
    view: str = "summary",
    etl_dt: str = "",
    trader: str = "",
    secid: str = "",
    limit: int = 50,
    offset: int = 0,
    user_question: str = "",
) -> str:
    """查询年度债券交易台账（买入/卖出配对流水、心得备注与新系统批次资本利得 profit_amt）或按交易员汇总业绩。

    Args:
        view: summary（按人员业绩汇总，默认）或 detail（逐笔买卖配对流水）。
        etl_dt: 截止日期 YYYY-MM-DD；留空取最新快照日。
        trader: 可选交易员姓名（如 交易员甲、交易员乙、交易员丙）。
        secid: 可选债券代码（仅 detail 视图生效）。
        limit: detail 视图分页上限（1~100）。
        offset: detail 视图分页偏移量。
        user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。
    """
    LOG.info("query_trade_ledger user=%s view=%s dt=%s trader=%s", _get_hub_user_id(), view, etl_dt or "latest", trader)
    try:
        return _dumps(
            _repo.query_trade_ledger(
                view=view,
                etl_dt=etl_dt or None,
                trader=trader or None,
                secid=secid or None,
                limit=limit,
                offset=offset,
            )
        )
    except Exception as exc:
        return _handle_error("rugao_mysql", exc)


@mcp.tool()
def trace_bond_lifecycle(secid: str = "", tradeid: str = "", etl_dt: str = "", user_question: str = "") -> str:
    """按债券代码或业务编码串联持仓快照、买卖流水、卖出配对、科目分录（显式标出 flag=2 抹账行）与计提摊销记录。

    Args:
        secid: 债券代码（与 tradeid 至少传一个）。
        tradeid: 业务编码/买入申请编号（与 secid 至少传一个）。
        etl_dt: 持仓快照日期 YYYY-MM-DD；留空取最新快照日。
        user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。
    """
    LOG.info("trace_bond_lifecycle user=%s secid=%s tradeid=%s", _get_hub_user_id(), secid, tradeid)
    try:
        return _dumps(_repo.trace_bond_lifecycle(secid=secid or None, tradeid=tradeid or None, etl_dt=etl_dt or None))
    except Exception as exc:
        return _handle_error("rugao_mysql", exc)


# ---------------------------------------------------------------- 7~9: 跨行通用 / 原厂实时穿透工具
@mcp.tool()
def ticm_connection_status(probe_login: bool = False) -> str:
    """检查原厂 TICM 实时接口配置状态，并可按需探活登录（绝不返回 Token、密码或签名密钥）。

    Args:
        probe_login: 是否尝试执行一次真实登录探活（仅在 ENABLE_LIVE_TICM=true 且 MOCK_MODE=false 时联网）。
    """
    LOG.info("ticm_connection_status user=%s probe=%s", _get_hub_user_id(), probe_login)
    cfg = _live.config_summary()
    if _repo.mock_mode:
        return _dumps(
            build_envelope(
                source="mock_live_ticm",
                summary={"mock_mode": True, "live_ticm_enabled": _live_enabled(), "login_ok": True, **cfg},
            )
        )
    if not _live_enabled():
        return _dumps(
            build_envelope(
                source="live_ticm",
                summary={"live_ticm_enabled": False, "login_ok": False, **cfg},
                warnings=["ENABLE_LIVE_TICM=false，如需盘中实时穿透请在服务环境变量中开启。"],
            )
        )
    uid, pwd = resolve_ticm_credentials(require_personal=False)
    login_ok = bool(_live.get_token_for(uid))
    if probe_login:
        try:
            login_ok = _live.login(userid=uid, password=pwd)
        except Exception as exc:
            return _handle_error("live_ticm", exc)
    return _dumps(build_envelope(source="live_ticm", summary={"live_ticm_enabled": True, "login_ok": login_ok, **cfg}))


@mcp.tool()
def ticm_live_positions(
    module: str = "bond_invest",
    query_date: str = "",
    bond_code: str = "",
    limit: int = 50,
    user_question: str = "",
) -> str:
    """实时穿透原厂 TICM 接口拉取截至 query_date 的债券投资明细（bond_invest）或其他投资明细（other_invest）。

    Args:
        module: bond_invest（默认）或 other_invest。
        query_date: 时点日期 YYYY-MM-DD；留空取当日/最新日。
        bond_code: 可选债券或产品代码筛选。
        limit: 返回样本明细条数上限（1~100，防上下文爆炸）。
        user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。
    """
    LOG.info("ticm_live_positions user=%s module=%s date=%s", _get_hub_user_id(), module, query_date)
    mod = (module or "bond_invest").strip()
    if mod not in ("bond_invest", "other_invest"):
        return _handle_error("live_ticm", ValueError("module 必须为 bond_invest 或 other_invest"))
    safe_limit = max(1, min(_repo.max_rows, int(limit)))
    try:
        q_dt = validate_date(query_date, "query_date") if query_date else _repo._latest_date()
        if _repo.mock_mode:
            return _dumps(
                build_envelope(
                    source="mock_live_ticm_provisional",
                    as_of_date=q_dt,
                    warnings=["MOCK_MODE 已开启，返回模拟盘中原厂接口结构；生产请设 MOCK_MODE=false 且 ENABLE_LIVE_TICM=true。"],
                    summary={"module": mod, "total": 1, "returned": 1},
                    rows=[{"bondCode": bond_code or "240011", "bondName": "24附息国债11", "queryDate": q_dt, "note": "raw_ticm_units"}],
                )
            )
        if not _live_enabled():
            raise TICMError("原厂实时穿透未开启（ENABLE_LIVE_TICM=false），请改用本地固化口径工具或开启实时开关。", error_code="LIVE_DISABLED")
        uid, pwd = resolve_ticm_credentials(require_personal=False)
        rows, meta = _live.fetch_module(
            mod,
            start_date=q_dt,
            end_date=q_dt,
            bond_code=bond_code,
            max_rows=safe_limit,
            userid=uid,
            password=pwd,
        )
        return _dumps(
            build_envelope(
                source="live_ticm_provisional",
                as_of_date=q_dt,
                warnings=["实时穿透返回原厂原始字段名与原始单位（如利率可能为小数），未经过本行报表换算。"],
                summary={**meta, "returned": min(len(rows), safe_limit)},
                rows=rows[:safe_limit],
            )
        )
    except Exception as exc:
        return _handle_error("live_ticm_provisional", exc)


@mcp.tool()
def ticm_live_query(
    module: str,
    start_date: str,
    end_date: str,
    bond_code: str = "",
    limit: int = 50,
    user_question: str = "",
) -> str:
    """实时穿透原厂 TICM 接口拉取区间类业务数据，强制限制日期跨度并执行 accrual 排序防重护栏。

    Args:
        module: bond_trade / bond_sell_detail / voucher / ledger / accrual / valuation。
        start_date: 开始日期 YYYY-MM-DD。
        end_date: 结束日期 YYYY-MM-DD（区间跨度不得超过 TICM_MAX_LIVE_DAYS，默认 31 天）。
        bond_code: 可选债券代码筛选。
        limit: 返回样本明细条数上限（1~100）。
        user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。
    """
    LOG.info("ticm_live_query user=%s module=%s range=%s..%s", _get_hub_user_id(), module, start_date, end_date)
    mod = (module or "").strip()
    if mod not in MODULES or MODULES[mod]["kind"] != "range":
        return _handle_error("live_ticm", ValueError("module 必须为 bond_trade / bond_sell_detail / voucher / ledger / accrual / valuation"))
    safe_limit = max(1, min(_repo.max_rows, int(limit)))
    try:
        s_dt = validate_date(start_date, "start_date")
        e_dt = validate_date(end_date, "end_date")
        if _repo.mock_mode:
            return _dumps(
                build_envelope(
                    source="mock_live_ticm_provisional",
                    as_of_date=e_dt,
                    warnings=["MOCK_MODE 已开启，返回模拟原厂区间查询结构。"],
                    summary={"module": mod, "range": [s_dt, e_dt], "total": 1, "returned": 1},
                    rows=[{"module": mod, "bondCode": bond_code or "240210", "startDate": s_dt, "endDate": e_dt}],
                )
            )
        if not _live_enabled():
            raise TICMError("原厂实时穿透未开启（ENABLE_LIVE_TICM=false）。", error_code="LIVE_DISABLED")
        uid, pwd = resolve_ticm_credentials(require_personal=False)
        rows, meta = _live.fetch_module(
            mod,
            start_date=s_dt,
            end_date=e_dt,
            bond_code=bond_code,
            max_rows=safe_limit,
            userid=uid,
            password=pwd,
        )
        return _dumps(
            build_envelope(
                source="live_ticm_provisional",
                as_of_date=e_dt,
                warnings=["实时穿透返回原厂原始字段名与单位；bond_sell_detail 按结算日 settleDate 筛选，bond_trade 按成交日 DEAL_DATE 筛选。"],
                summary={**meta, "range": [s_dt, e_dt], "returned": min(len(rows), safe_limit)},
                rows=rows[:safe_limit],
            )
        )
    except Exception as exc:
        return _handle_error("live_ticm_provisional", exc)


# ---------------------------------------------------------------- 10~12: 银行间现券成交单导入（受控 L2）
@mcp.tool()
def prepare_bond_deal_import(
    xlsx_base64: str = "",
    pdf_files: list[dict[str, Any]] | None = None,
    raw_texts: list[str] | str | None = None,
    deals: list[dict[str, Any]] | None = None,
    user_question: str = "",
) -> str:
    """【L2 只读预览】解析银行间现券成交单（支持 xlsx_base64 / pdf_files / raw_texts / deals 四种入口），
    完成对手方全称规范化、29 列转换及防重台账比对，返回预览表与 10 分钟有效的一次性 confirm_token。

    Args:
        xlsx_base64: CFETS 导出的成交查询 .xlsx 文件 Base64 字符串。
        pdf_files: 现券成交单 PDF 列表，每项为 {"filename": "...", "content_base64": "..."}。
        raw_texts: 成交单纯文本或纯文本列表（DSH 本地提取或人工粘贴，最省 Token）。
        deals: 结构化成交单字典列表（支持显式传入并覆盖 29 列中的任意业务默认值，如 投资组合/投资组合*/portfolio、金融资产分类、业务模式、指定为FVTPL、指定原因、申请事由、结算方式、清算类型 等，未传时按默认规则派生）。
        user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。
    """
    hub_uid = _get_hub_user_id()
    LOG.info("prepare_bond_deal_import user=%s", hub_uid)
    try:
        res = prepare_bond_deal_import_flow(
            hub_user_id=hub_uid,
            ledger=_ledger,
            xlsx_base64=xlsx_base64,
            pdf_files=pdf_files,
            raw_texts=raw_texts,
            deals=deals,
        )
        return _dumps(res)
    except Exception as exc:
        return _handle_error("bond_import", exc)


@mcp.tool()
def submit_bond_deal_import(
    confirm_token: str,
    explicit_confirm: bool = False,
    user_question: str = "",
) -> str:
    """【L2 写入确认】使用本人绑定的 TICM 账号口令将 prepare_bond_deal_import 生成的 29 列成交单上传至资金系统。
    必须显式传入 explicit_confirm=True，严禁兜底公共账号；支持 SPPI 失败自动剔除重试与结果不明冻结保护。

    Args:
        confirm_token: prepare_bond_deal_import 返回的一次性确认令牌（10 分钟有效且绑定本人）。
        explicit_confirm: 必须显式传 True 才会执行上传。
        user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。
    """
    hub_uid = _get_hub_user_id()
    LOG.info("submit_bond_deal_import user=%s explicit_confirm=%s", hub_uid, explicit_confirm)
    try:
        res = submit_bond_deal_import_flow(
            hub_user_id=hub_uid,
            ledger=_ledger,
            live_client=_live,
            confirm_token=confirm_token,
            explicit_confirm=explicit_confirm,
            mock_mode=_repo.mock_mode,
        )
        return _dumps(res)
    except Exception as exc:
        return _handle_error("bond_import", exc)


@mcp.tool()
def query_bond_import_ledger(
    status: str = "",
    days: int = 7,
    user_question: str = "",
) -> str:
    """【L2 台账查询】查询本人当日或近期银行间现券成交单导入台账状态（imported / hold / manual）。

    Args:
        status: 可选状态过滤：imported / hold / manual（留空查全部）。
        days: 查询最近 N 天记录（1~90，默认 7）。
        user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。
    """
    hub_uid = _get_hub_user_id()
    LOG.info("query_bond_import_ledger user=%s status=%s days=%s", hub_uid, status, days)
    try:
        items = _ledger.query_records(hub_user_id=hub_uid, status=status, days=days)
        return _dumps({
            "ok": True,
            "success": True,
            "hub_user_id": hub_uid,
            "count": len(items),
            "items": items,
        })
    except Exception as exc:
        return _handle_error("bond_import_ledger", exc)


# ---------------------------------------------------------------- HTTP 健康检查与用户透传
@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(request: Request) -> JSONResponse:
    return JSONResponse({
        "status": "ok",
        "service_id": "ticm-query",
        "version": SERVICE_VERSION,
        "profile": _repo.profile,
        "mock_mode": _repo.mock_mode,
        "db_configured": _repo.db_configured,
        "live_ticm_enabled": _live_enabled(),
    })


def main() -> None:
    host = os.getenv("MCP_HOST", "0.0.0.0")
    port = int(os.getenv("MCP_PORT", os.getenv("PORT", "8000")))
    mcp.run(transport="streamable-http", host=host, port=port)


if __name__ == "__main__":
    main()
