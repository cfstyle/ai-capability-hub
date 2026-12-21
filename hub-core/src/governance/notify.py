"""非阻塞权限申请/审批 Webhook 通知模块"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import httpx

from src.config import load_config
from src.registry.models import PermissionRequest

logger = logging.getLogger(__name__)


def _format_utc_z(dt: Optional[datetime]) -> str:
    if dt is None:
        return ""
    target = dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    return target.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_permission_webhook_payload(
    event: str,
    req: PermissionRequest,
    reviewer_ip: str = "",
) -> Dict[str, Any]:
    tool_id = ",".join(req.tool_ids) if req.tool_ids else ""
    tool_name = ",".join(req.tool_names) if req.tool_names else tool_id
    payload: Dict[str, Any] = {
        "event": event,
        "request_id": req.id,
        "user_id": req.user_id,
        "tool_id": tool_id,
        "tool_name": tool_name,
        "service_id": req.service_id,
        "reason": req.reason or "",
        "status": req.status.value if hasattr(req.status, "value") else str(req.status),
        "reviewer": req.reviewed_by or "",
        "review_comment": req.comment or "",
        "created_at": _format_utc_z(req.created_at),
    }
    if reviewer_ip:
        payload["reviewer_ip"] = reviewer_ip
    return payload


async def _post_webhook(url: str, api_key: str, payload: Dict[str, Any]) -> None:
    headers: Dict[str, str] = {"Content-Type": "application/json"}
    if api_key:
        headers["X-Internal-Api-Key"] = api_key
        headers["X-Admin-Key"] = api_key
    try:
        async with httpx.AsyncClient(timeout=3.0, trust_env=False) as client:
            resp = await client.post(url, json=payload, headers=headers)
            if resp.status_code >= 400:
                logger.error(
                    "Permission notify webhook returned HTTP %s (event=%s, request_id=%s): %s",
                    resp.status_code,
                    payload.get("event"),
                    payload.get("request_id"),
                    (resp.text or "")[:200],
                )
    except Exception as exc:
        logger.error(
            "Permission notify webhook failed (event=%s, request_id=%s): %s",
            payload.get("event"),
            payload.get("request_id"),
            exc,
        )


def dispatch_permission_notify(
    event: str,
    req: PermissionRequest,
    reviewer_ip: str = "",
) -> Optional[asyncio.Task[Any]]:
    """非阻塞触发权限通知回调；未配置 RGONE_NOTIFY_WEBHOOK_URL 时静默跳过。"""
    cfg = load_config()
    webhook_url = (os.getenv("RGONE_NOTIFY_WEBHOOK_URL") or cfg.rgone_notify_webhook_url or "").strip()
    if not webhook_url:
        return None
    api_key = (
        os.getenv("RGONE_NOTIFY_API_KEY")
        or cfg.rgone_notify_api_key
        or os.getenv("HUB_INTERNAL_SERVICE_SECRET")
        or cfg.internal_service_secret
        or os.getenv("HUB_ADMIN_API_KEY")
        or cfg.admin_api_key
        or ""
    ).strip()
    payload = build_permission_webhook_payload(event, req, reviewer_ip=reviewer_ip)
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    return loop.create_task(_post_webhook(webhook_url, api_key, payload))
