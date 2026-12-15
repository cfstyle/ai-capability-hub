from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import httpx
from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_request
from starlette.requests import Request
from starlette.responses import JSONResponse

SERVICE_NAME = os.getenv("MCP_SERVICE_NAME", "rgone-portal")
SERVICE_VERSION = "1.0.5"
HOST = os.getenv("MCP_HOST", "127.0.0.1")
PORT = int(os.getenv("MCP_PORT", "8093"))
BEIJING_TZ = timezone(timedelta(hours=8))


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


RGONE_BASE_URL = (
    os.getenv("RGONE_API_BASE_URL")
    or os.getenv("RGONE_BASE_URL")
    or "http://backend:8000"
).strip().rstrip("/")
RGONE_PUBLIC_URL = os.getenv("RGONE_PUBLIC_URL", "").strip().rstrip("/")
RGONE_INTERNAL_SECRET = os.getenv("RGONE_INTERNAL_SECRET", "").strip()
MOCK_MODE = _env_bool("MOCK_MODE", False)
MOCK_DEFAULT_USER = os.getenv("MOCK_DEFAULT_USER", "100001").strip()

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
)
logger = logging.getLogger(SERVICE_NAME)

mcp = FastMCP(SERVICE_NAME)


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_request: Request) -> JSONResponse:
    return JSONResponse(
        {
            "status": "healthy",
            "service": SERVICE_NAME,
            "version": SERVICE_VERSION,
            "mock_mode": MOCK_MODE,
            "upstream_configured": bool(RGONE_BASE_URL and RGONE_INTERNAL_SECRET),
            "timestamp": datetime.now(BEIJING_TZ).isoformat(),
        },
        status_code=200,
    )


def _resolve_current_user() -> str:
    """从 Hub 透传请求头提取当前登录员工工号。"""
    try:
        http_req = get_http_request()
        emp_no = http_req.headers.get("X-Hub-User-Id", "").strip()
        if emp_no and emp_no.lower() != "guest":
            return emp_no
    except Exception:
        logger.debug("当前调用上下文未获取到 HTTP Request 对象")

    if MOCK_MODE:
        return MOCK_DEFAULT_USER
    return ""


@mcp.tool()
async def submit_article_to_square(
    title: str,
    summary: str,
    content: str,
    category: str = "实战案例",
    tags: Optional[list[str]] = None,
) -> dict[str, Any]:
    """
    将实战经验、提示词模板或排障总结投稿至 RgOne「案例广场」（提交后进入管理员审核队列，审核通过后公开展示）。

    适用场景：将本次对话沉淀出的最佳实践、Prompt 技巧、SQL 排障或业务分析案例投稿分享至 RgOne 案例广场。
    触发关键词：投稿、案例广场、分享案例、发布文章、沉淀经验、提交到 RgOne。
    工具优先级：当用户要求将内容投稿或发布到 RgOne 案例广场时，**优先调用本工具**，不要仅生成本地 Markdown 文件替代投稿动作。

    Args:
        title: 文章标题（必填，不超过 256 字）。
        summary: 文章简要摘要（1–2 句话概括背景与亮点）。
        content: Markdown 格式正文内容（必填，注意脱敏处理敏感客户或密钥信息）。
        category: 分类名称，默认「实战案例」（可选：入门指南 / 提效秘籍 / 代码实践 / 风控合规 / 实战案例）。
        tags: 可选标签列表，例如 ["对公授信", "SQL调优"]。
    """
    clean_title = (title or "").strip()
    clean_content = (content or "").strip()
    if not clean_title or not clean_content:
        return {
            "success": False,
            "error_code": "INVALID_PARAMS",
            "message": "文章标题 title 与正文 content 不能为空。",
        }

    emp_no = _resolve_current_user()
    if not emp_no:
        return {
            "success": False,
            "error_code": "INVALID_CREDENTIALS",
            "message": "未识别到当前登录员工工号（请求头缺少 X-Hub-User-Id），无法归属投稿作者。",
        }

    clean_summary = (summary or "").strip()
    clean_category = (category or "实战案例").strip() or "实战案例"
    clean_tags = [str(tag).strip() for tag in (tags or []) if str(tag).strip()][:10]

    if MOCK_MODE:
        return {
            "success": True,
            "mock": True,
            "id": 0,
            "title": clean_title,
            "review_status": "pending",
            "message": f"[模拟模式] 《{clean_title}》已提交待管理员审核（作者工号：{emp_no}）。",
        }

    if not RGONE_INTERNAL_SECRET:
        return {
            "success": False,
            "error_code": "DOWNSTREAM_UNAVAILABLE",
            "message": (
                "未配置 RGONE_INTERNAL_SECRET，请在管理后台「MCP 能力中心 -> rgone-portal -> 环境变量」中"
                "填写与 RgOne .env 中 CAPABILITY_HUB_INTERNAL_SECRET 完全一致的密钥并保存重启。"
            ),
        }

    url = f"{RGONE_BASE_URL}/api/v1/articles/internal/submit"
    payload = {
        "emp_no": emp_no,
        "title": clean_title[:256],
        "summary": clean_summary[:512] if clean_summary else None,
        "content": clean_content,
        "category": clean_category[:64],
        "tags": clean_tags,
    }

    try:
        async with httpx.AsyncClient(trust_env=False, timeout=10.0) as client:
            resp = await client.post(
                url,
                json=payload,
                headers={"X-Internal-Secret": RGONE_INTERNAL_SECRET},
            )
    except httpx.TimeoutException:
        return {
            "success": False,
            "error_code": "DOWNSTREAM_UNAVAILABLE",
            "message": "连接 RgOne 案例投稿接口超时，请稍后重试。",
        }
    except httpx.RequestError as exc:
        logger.error("投稿至 RgOne 网络异常: %s", exc)
        return {
            "success": False,
            "error_code": "DOWNSTREAM_UNAVAILABLE",
            "message": "无法连接 RgOne 门户后端服务，请检查服务连通性。",
        }

    if resp.status_code in {401, 403}:
        return {
            "success": False,
            "error_code": "INVALID_CREDENTIALS",
            "message": (
                f"RgOne 内部鉴权被拒绝（HTTP {resp.status_code}）。请核对 rgone-portal 的 "
                "RGONE_INTERNAL_SECRET 是否与 RgOne .env 中的 CAPABILITY_HUB_INTERNAL_SECRET 完全一致。"
            ),
        }

    if not (200 <= resp.status_code < 300):
        detail = ""
        try:
            detail = str(resp.json().get("detail") or "")
        except Exception:
            detail = resp.text[:200]
        return {
            "success": False,
            "error_code": "DOWNSTREAM_ERROR",
            "message": f"案例投稿失败（HTTP {resp.status_code}）：{detail or '门户服务返回异常'}",
        }

    data = resp.json()
    return {
        "success": True,
        "id": data.get("id"),
        "title": data.get("title", clean_title),
        "review_status": data.get("review_status", "pending"),
        "message": f"《{data.get('title', clean_title)}》已提交待管理员审核（文章 ID：{data.get('id')}），审核通过后将在案例广场公开展示。",
    }


@mcp.tool()
async def create_analysis_share(
    title: str,
    markdown: str,
    question: str = "",
    description: str = "",
    access_scope: str = "intranet",
    charts: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """
    将本次分析报告、巡检结论或排查结果生成行内可交互短链接（/s/xxxx），方便在浏览器打开或通过企业微信小秘书卡片推送给本人。

    适用场景：定时任务执行完成后生成报告短链、将长篇数据分析结论沉淀为可分享网页链接、发送小秘书卡片前先生成详情跳转链接。
    触发关键词：生成短链、分享链接、生成报告链接、分析快照、分享分析结果、发到小秘书。
    工具优先级：当用户希望把分析结果生成短链接，或需要将完整报告附带在企业微信小秘书通知中时，**优先调用本工具**。
    图文穿插指引：当同时传入 charts 时，请在 markdown 对应章节正文下方单独一行写入 [[RGONE_CHART:<chart.id>]] 实现图文穿插；未写占位符的图表将统一展示在报告文末。
    卡片推送联动：调用 xiaomishu 推送卡片时可将返回的 cover_url 作为 picurl 传入（即使省略，xiaomishu 也会自动推导）。

    Args:
        title: 报告或分享标题（必填，不超过 128 字）。
        markdown: Markdown 格式的分析正文内容（必填，注意脱敏处理敏感客户信息；如需图文穿插，在对应章节正文下方单独一行写入 [[RGONE_CHART:<chart.id>]]）。
        question: 可选的原始提问或定时任务指令描述（不超过 8000 字）。
        description: 可选的导读或口径说明（1-2 句话，不超过 500 字）。
        access_scope: 访问权限，默认 "intranet"（行内免登只读）；可选 "login"（需工号登录后查看）。
        charts: 可选的 ECharts 图表列表，每项形如 {"id": "chart-1", "title": "图表标题", "option": {...}}；未在 markdown 中引用占位符的图表将统一展示在报告文末。
    """
    clean_title = (title or "").strip()
    clean_markdown = (markdown or "").strip()
    clean_charts = charts if isinstance(charts, list) else []
    if not clean_title:
        return {"success": False, "error_code": "INVALID_PARAMS", "message": "分享标题 title 不能为空。"}
    if not clean_markdown and not clean_charts:
        return {"success": False, "error_code": "INVALID_PARAMS", "message": "正文 markdown 与图表 charts 不能同时为空。"}

    scope = (access_scope or "intranet").strip().lower()
    if scope not in {"intranet", "login"}:
        scope = "intranet"

    emp_no = _resolve_current_user()
    if not emp_no:
        return {
            "success": False,
            "error_code": "INVALID_CREDENTIALS",
            "message": "未识别到当前登录员工工号（请求头缺少 X-Hub-User-Id），无法创建分析分享。",
        }

    if MOCK_MODE:
        mock_code = "Mock8AbC"
        origin = RGONE_PUBLIC_URL or "http://one.rg"
        share_link = f"{origin}/s/{mock_code}"
        cover_url = f"{share_link.rstrip('/')}/cover.jpg" if share_link and mock_code else ""
        return {
            "success": True,
            "mock": True,
            "short_code": mock_code,
            "share_url": share_link,
            "cover_url": cover_url,
            "title": clean_title[:128],
            "access_scope": scope,
            "message": f"[模拟模式] 已生成分析短链：{share_link}",
        }

    if not RGONE_INTERNAL_SECRET:
        return {
            "success": False,
            "error_code": "DOWNSTREAM_UNAVAILABLE",
            "message": "未配置 RGONE_INTERNAL_SECRET，请在管理后台补充与 RgOne CAPABILITY_HUB_INTERNAL_SECRET 一致的密钥。",
        }

    url = f"{RGONE_BASE_URL}/api/v1/shares/internal/create"
    payload = {
        "emp_no": emp_no,
        "title": clean_title[:128],
        "description": (description or "").strip()[:500],
        "access_scope": scope,
        "payload": {
            "question": (question or "").strip()[:8000],
            "markdown": clean_markdown,
            "charts": clean_charts,
            "used_services": [],
        },
    }

    try:
        async with httpx.AsyncClient(trust_env=False, timeout=10.0) as client:
            resp = await client.post(
                url,
                json=payload,
                headers={"X-Internal-Secret": RGONE_INTERNAL_SECRET},
            )
    except httpx.TimeoutException:
        return {"success": False, "error_code": "DOWNSTREAM_UNAVAILABLE", "message": "连接 RgOne 生成短链接口超时。"}
    except httpx.RequestError as exc:
        logger.error("生成分析短链网络异常: %s", exc)
        return {"success": False, "error_code": "DOWNSTREAM_UNAVAILABLE", "message": "无法连接 RgOne 门户后端服务。"}

    if resp.status_code in {401, 403}:
        return {"success": False, "error_code": "INVALID_CREDENTIALS", "message": f"RgOne 内部鉴权被拒绝（HTTP {resp.status_code}）。"}

    if not (200 <= resp.status_code < 300):
        detail = ""
        try:
            detail = str(resp.json().get("detail") or "")
        except Exception:
            detail = resp.text[:200]
        return {"success": False, "error_code": "DOWNSTREAM_ERROR", "message": f"生成分享短链失败（HTTP {resp.status_code}）：{detail or '门户返回异常'}"}

    data = resp.json()
    short_code = data.get("short_code", "")
    share_link = data.get("share_url", "")
    if RGONE_PUBLIC_URL and short_code:
        share_link = f"{RGONE_PUBLIC_URL}/s/{short_code}"
    cover_url = f"{share_link.rstrip('/')}/cover.jpg" if share_link and short_code else ""

    return {
        "success": True,
        "short_code": short_code,
        "share_url": share_link,
        "cover_url": cover_url,
        "title": data.get("title", clean_title),
        "access_scope": data.get("access_scope", scope),
        "message": f"已生成分析成果短链：{share_link}",
    }


if __name__ == "__main__":
    logger.info(
        "Starting %s v%s on %s:%s (BASE_URL=%s, MOCK_MODE=%s)",
        SERVICE_NAME,
        SERVICE_VERSION,
        HOST,
        PORT,
        RGONE_BASE_URL,
        MOCK_MODE,
    )
    mcp.run(transport="streamable-http", host=HOST, port=PORT)
