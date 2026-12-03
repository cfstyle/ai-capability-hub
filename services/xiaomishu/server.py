from __future__ import annotations

import json
import logging
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import httpx
from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_request
from starlette.requests import Request
from starlette.responses import JSONResponse

# =============================================================================
# 基础运行配置（由 Hub PluginManager 环境变量注入或使用默认值）
# =============================================================================
SERVICE_NAME = os.getenv("MCP_SERVICE_NAME", "xiaomishu")
SERVICE_VERSION = "1.0.2"
HOST = os.getenv("MCP_HOST", "127.0.0.1")
PORT = int(os.getenv("MCP_PORT", "8090"))

BEIJING_TZ = timezone(timedelta(hours=8))


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = float(raw.strip())
        return val if val > 0 else default
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = int(raw.strip())
        return val if val > 0 else default
    except ValueError:
        return default


# 服务级运行配置（对应 manifest.json 的 env_schema，可在 RgOne 后台可视化维护）
MOCK_MODE = _env_bool("MOCK_MODE", True)
XIAOMISHU_PUSH_URL = os.getenv("XIAOMISHU_PUSH_URL", "").strip()
XIAOMISHU_MSG_SOURCE = os.getenv("XIAOMISHU_MSG_SOURCE", "RgOne").strip()
XIAOMISHU_INCLUDE_TIMESTAMP = _env_bool("XIAOMISHU_INCLUDE_TIMESTAMP", True)
XIAOMISHU_API_CONTENT_TYPE = os.getenv("XIAOMISHU_API_CONTENT_TYPE", "json").strip().lower()
XIAOMISHU_USER_PREFIX = os.getenv("XIAOMISHU_USER_PREFIX", "").strip()
XIAOMISHU_API_TIMEOUT = _env_float("XIAOMISHU_API_TIMEOUT", 8.0)
XIAOMISHU_MAX_CONTENT_LENGTH = _env_int("XIAOMISHU_MAX_CONTENT_LENGTH", 2000)
XIAOMISHU_EXTRA_HEADERS_JSON = os.getenv("XIAOMISHU_EXTRA_HEADERS_JSON", "").strip()
# 仅在 MOCK_MODE=true 且未处于 HTTP 请求上下文时生效，用于本机纯函数单测/调试
MOCK_DEFAULT_USER = os.getenv("MOCK_DEFAULT_USER", "100001").strip()
DEFAULT_EMP_NO_PATTERN = r"^[0-9]{6,10}$"
XIAOMISHU_EMP_NO_PATTERN = os.getenv("XIAOMISHU_EMP_NO_PATTERN", DEFAULT_EMP_NO_PATTERN).strip() or DEFAULT_EMP_NO_PATTERN
_FORBIDDEN_SEPARATORS = ("|", ",", "，", ";", "；", "、")

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
)
logger = logging.getLogger(SERVICE_NAME)

mcp = FastMCP(SERVICE_NAME)


# =============================================================================
# 健康探针（ACH 强校验项）
# =============================================================================
@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_request: Request) -> JSONResponse:
    return JSONResponse(
        {
            "status": "healthy",
            "service": SERVICE_NAME,
            "version": SERVICE_VERSION,
            "mock_mode": MOCK_MODE,
            "upstream_configured": bool(XIAOMISHU_PUSH_URL),
            "content_type": XIAOMISHU_API_CONTENT_TYPE,
            "msg_source": XIAOMISHU_MSG_SOURCE,
            "timestamp": datetime.now(BEIJING_TZ).isoformat(),
        },
        status_code=200,
    )


# =============================================================================
# 内部辅助函数
# =============================================================================
def _resolve_current_user() -> str:
    """从 Hub 透传请求头中提取当前登录员工工号。
    若当前处于 HTTP 请求上下文但缺失或为 guest，绝不回退到 MOCK_DEFAULT_USER。
    """
    try:
        http_req = get_http_request()
    except Exception:
        logger.debug("当前调用上下文未获取到 HTTP Request 对象")
        return MOCK_DEFAULT_USER if MOCK_MODE else ""

    emp_no = http_req.headers.get("X-Hub-User-Id", "").strip()
    if not emp_no or emp_no.lower() == "guest":
        return ""
    return emp_no


def _validate_and_build_touser(raw_emp_no: str) -> str:
    """
    不可绕过的接收人硬编码白名单校验（最后一道红线）：
    1. 仅接受单个经 strip 的员工工号；
    2. 严禁空值、@all（忽略大小写）、all 及任何 @ / 通配符（*、?）；
    3. 严禁任何多用户分隔符（|、,、，、;、；、空白符）；
    4. 严格匹配工号白名单正则（默认 ^[0-9]{6,10}$）。
    """
    emp_no = (raw_emp_no or "").strip()
    if not emp_no:
        raise ValueError("未识别到当前登录员工工号（请求头缺少 X-Hub-User-Id），拒绝发送小秘书消息。")

    lowered = emp_no.lower()
    if lowered in {"@all", "all"} or "@" in emp_no or "*" in emp_no or "?" in emp_no:
        raise ValueError(f"安全拦截：禁止使用广播或通配符接收人（{emp_no!r}）。")

    if any(sep in emp_no for sep in _FORBIDDEN_SEPARATORS) or any(ch.isspace() for ch in emp_no):
        raise ValueError(f"安全拦截：接收人工号禁止包含多用户分隔符或空白符（{emp_no!r}）。")

    pattern = os.getenv("XIAOMISHU_EMP_NO_PATTERN", XIAOMISHU_EMP_NO_PATTERN).strip() or DEFAULT_EMP_NO_PATTERN
    if not re.fullmatch(pattern, emp_no):
        raise ValueError(f"安全拦截：工号格式不符合白名单规范（{emp_no!r}）。")

    prefix = XIAOMISHU_USER_PREFIX
    if prefix and (
        "@" in prefix
        or "*" in prefix
        or "?" in prefix
        or any(sep in prefix for sep in _FORBIDDEN_SEPARATORS)
        or any(ch.isspace() for ch in prefix)
    ):
        raise ValueError("安全拦截：XIAOMISHU_USER_PREFIX 包含非法字符。")

    return f"{prefix}{emp_no}" if prefix else emp_no


def _build_extra_headers() -> dict[str, str]:
    """解析可选附加请求头（日志严禁打印头值，避免敏感凭据泄露）。"""
    if not XIAOMISHU_EXTRA_HEADERS_JSON:
        return {}
    try:
        parsed = json.loads(XIAOMISHU_EXTRA_HEADERS_JSON)
        if isinstance(parsed, dict):
            return {str(k): str(v) for k, v in parsed.items()}
    except Exception:
        logger.warning("XIAOMISHU_EXTRA_HEADERS_JSON 格式无效，已忽略")
    return {}


def _build_message_content(
    content: str,
    title: Optional[str] = None,
    now_bj: Optional[datetime] = None,
) -> str:
    """
    组装小秘书消息正文，严格对齐 RgOne XiaomishuService 的内网报文惯例：
      时间: YYYY-MM-DD HH:MM:SS
      来源: RgOne
      【标题】（可选）
      正文内容
    若调用方正文已显式包含来源行，则不重复拼接。
    """
    body = content.strip()
    lines: list[str] = []

    if XIAOMISHU_INCLUDE_TIMESTAMP:
        ts = (now_bj or datetime.now(BEIJING_TZ)).strftime("%Y-%m-%d %H:%M:%S")
        lines.append(f"时间: {ts}")

    if XIAOMISHU_MSG_SOURCE:
        source_line = f"来源: {XIAOMISHU_MSG_SOURCE}"
        has_source = (
            source_line in body
            or f"来源:{XIAOMISHU_MSG_SOURCE}" in body
            or f"来源：{XIAOMISHU_MSG_SOURCE}" in body
        )
        if not has_source:
            lines.append(source_line)

    if title and title.strip():
        lines.append(f"【{title.strip()}】")

    lines.append(body)
    return "\n".join(lines)


def _parse_downstream_result(resp: httpx.Response) -> tuple[bool, str, Any]:
    """
    对齐 RgOne backend/app/services/xiaomishu_service.py 的下游响应校验逻辑：
    - errcode 非 0 视为业务失败
    - success 为 False 视为业务失败
    - 兼容常见 code 字段（非 0/200/0000/000000 视为失败）
    """
    content_type = (resp.headers.get("content-type") or "").lower()
    if "application/json" not in content_type:
        try:
            data = resp.json()
        except ValueError:
            text = resp.text.strip()
            return True, text or "ok", {"raw_text": text[:300]}
    else:
        try:
            data = resp.json()
        except ValueError:
            text = resp.text.strip()
            return True, text or "ok", {"raw_text": text[:300]}

    if isinstance(data, dict):
        errcode = data.get("errcode")
        if errcode is not None and str(errcode) != "0":
            msg = str(data.get("errmsg") or data.get("message") or "业务接口拒绝")
            return False, msg, data
        if data.get("success") is False:
            msg = str(data.get("message") or data.get("msg") or "业务执行失败")
            return False, msg, data
        if "code" in data and str(data.get("code")) not in {"0", "200", "0000", "000000"}:
            msg = str(data.get("message") or data.get("msg") or "业务接口返回异常状态码")
            return False, msg, data

    return True, "ok", data


async def _post_secretary_api(emp_no: str, final_content: str) -> dict[str, Any]:
    """
    底层推送函数：严格锁定单工号接收人，构造请求体前强制执行不可绕过的白名单断言。
    """
    touser = _validate_and_build_touser(emp_no)
    payload = {
        "touser": touser,
        "content": final_content,
    }
    sent_at = datetime.now(BEIJING_TZ).isoformat()

    if MOCK_MODE:
        mock_msg_id = f"mock-xms-{uuid.uuid4().hex[:12]}"
        logger.info(
            "[MOCK] 小秘书消息推送成功: touser=%s, length=%d, msg_id=%s",
            touser,
            len(final_content),
            mock_msg_id,
        )
        return {
            "success": True,
            "mock": True,
            "data": {
                "msg_id": mock_msg_id,
                "touser": touser,
                "final_content": final_content,
                "sent_at": sent_at,
            },
            "message": f"[模拟模式] 已通过企业微信小秘书向本人（{touser}）推送消息。",
        }

    if not XIAOMISHU_PUSH_URL:
        logger.error("未配置 XIAOMISHU_PUSH_URL，无法调用内网小秘书接口")
        return {
            "success": False,
            "error_code": "DOWNSTREAM_UNAVAILABLE",
            "message": "小秘书内网推送地址（XIAOMISHU_PUSH_URL）尚未配置，请在 RgOne 后台「运行配置」中填写并重启服务。",
        }

    request_kwargs: dict[str, Any] = (
        {"data": payload} if XIAOMISHU_API_CONTENT_TYPE == "form" else {"json": payload}
    )
    extra_headers = _build_extra_headers()
    if extra_headers:
        request_kwargs["headers"] = extra_headers

    try:
        async with httpx.AsyncClient(trust_env=False, timeout=XIAOMISHU_API_TIMEOUT) as client:
            resp = await client.post(XIAOMISHU_PUSH_URL, **request_kwargs)
    except httpx.TimeoutException:
        logger.warning("调用小秘书接口超时: touser=%s, timeout=%ss", touser, XIAOMISHU_API_TIMEOUT)
        return {
            "success": False,
            "error_code": "DOWNSTREAM_UNAVAILABLE",
            "message": f"企业微信小秘书内网接口响应超时（>{XIAOMISHU_API_TIMEOUT}s），请稍后重试。",
        }
    except httpx.RequestError as exc:
        logger.error("调用小秘书接口网络异常: touser=%s, err=%s", touser, exc)
        return {
            "success": False,
            "error_code": "DOWNSTREAM_UNAVAILABLE",
            "message": "无法连接企业微信小秘书内网推送服务，请检查内网连通性或服务状态。",
        }

    if resp.status_code in {401, 403}:
        logger.warning("小秘书接口鉴权失败: status=%d, touser=%s", resp.status_code, touser)
        return {
            "success": False,
            "error_code": "INVALID_CREDENTIALS",
            "message": f"小秘书接口鉴权被拒绝（HTTP {resp.status_code}），请在 RgOne 后台核查附加鉴权配置。",
        }

    if resp.status_code >= 500:
        logger.error("小秘书接口返回服务端异常: status=%d, touser=%s", resp.status_code, touser)
        return {
            "success": False,
            "error_code": "DOWNSTREAM_UNAVAILABLE",
            "message": f"企业微信小秘书内网服务响应异常（HTTP {resp.status_code}），请稍后重试。",
        }

    if resp.status_code != 200:
        logger.warning("小秘书接口返回非 200 状态: status=%d, touser=%s", resp.status_code, touser)
        return {
            "success": False,
            "error_code": "DOWNSTREAM_ERROR",
            "message": f"小秘书接口拒绝了本次请求（HTTP {resp.status_code}），请核查接口地址或请求体格式（json/form）。",
        }

    ok, detail_msg, raw_data = _parse_downstream_result(resp)
    if not ok:
        logger.warning("小秘书业务推送失败: touser=%s, detail=%s", touser, detail_msg)
        return {
            "success": False,
            "error_code": "DOWNSTREAM_ERROR",
            "message": f"小秘书推送失败：{detail_msg}",
            "upstream_response": raw_data,
        }

    logger.info("小秘书消息推送成功: touser=%s, length=%d", touser, len(final_content))
    return {
        "success": True,
        "mock": False,
        "data": {
            "touser": touser,
            "final_content": final_content,
            "sent_at": sent_at,
            "upstream_response": raw_data,
        },
        "message": f"已通过企业微信小秘书向本人（{touser}）推送消息。",
    }


# =============================================================================
# MCP Tool 定义
# =============================================================================
@mcp.tool()
async def send_wecom_to_self(
    content: str,
    title: Optional[str] = None,
) -> dict[str, Any]:
    """
    通过行内企业微信“小秘书”应用向当前登录员工本人发送工作提醒或即时消息通知。
    为保障合规与防群发滥用，接收人严格锁定为当前登录员工本人，并自动附带北京时间与来源标识（默认：来源: RgOne）。

    适用场景：将对话总结、排查结论、待办提醒或指标简报推送到员工本人的企业微信。
    触发关键词：小秘书、企业微信通知、发给我、微信提醒、推送消息、发送简报。
    工具优先级：当用户明确要求通过企业微信或小秘书发送通知/提醒给自己时，**优先调用本工具**，不要改用本地脚本或通用 HTTP 请求工具。

    Args:
        content: 要发送的消息正文内容（必填，建议简洁明了，总长度不超过 2000 字符）。
        title: 可选的消息标题，填写后将以【标题】格式显示在正文上方。
    """
    if not content or not content.strip():
        return {
            "success": False,
            "error_code": "INVALID_PARAMS",
            "message": "消息正文 content 不能为空。",
        }

    emp_no = _resolve_current_user()
    if not emp_no:
        return {
            "success": False,
            "error_code": "INVALID_CREDENTIALS",
            "message": "未识别到当前登录员工工号（请求头缺少 X-Hub-User-Id），无法向本人推送小秘书消息。",
        }

    try:
        _validate_and_build_touser(emp_no)
    except ValueError as exc:
        return {
            "success": False,
            "error_code": "INVALID_PARAMS",
            "message": str(exc),
        }

    final_content = _build_message_content(content=content, title=title)
    if len(final_content) > XIAOMISHU_MAX_CONTENT_LENGTH:
        return {
            "success": False,
            "error_code": "INVALID_PARAMS",
            "message": f"消息总长度（含时间、来源与标题）超出上限 {XIAOMISHU_MAX_CONTENT_LENGTH} 字符，请精简后重试。",
        }

    return await _post_secretary_api(emp_no=emp_no, final_content=final_content)


if __name__ == "__main__":
    logger.info(
        "Starting %s v%s on %s:%s (MOCK_MODE=%s, CONTENT_TYPE=%s, UPSTREAM_CONFIGURED=%s)",
        SERVICE_NAME,
        SERVICE_VERSION,
        HOST,
        PORT,
        MOCK_MODE,
        XIAOMISHU_API_CONTENT_TYPE,
        bool(XIAOMISHU_PUSH_URL),
    )
    mcp.run(transport="streamable-http", host=HOST, port=PORT)
