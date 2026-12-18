# -*- coding: utf-8 -*-
"""员工组织画像解析与 TTL 缓存模块（零新增环境变量配置）。

复用现有 RGONE_NOTIFY_WEBHOOK_URL 与 HUB_INTERNAL_SERVICE_SECRET 向 RgOne 内部接口
按工号拉取员工组织画像，供下游受信任内网 MCP 消费。
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import time
import weakref
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple
from urllib.parse import quote, urlparse

import httpx

from src.config import load_config

logger = logging.getLogger(__name__)

POSITIVE_TTL_SECONDS = 300.0
NEGATIVE_TTL_SECONDS = 60.0
CIRCUIT_BREAKER_COOLDOWN_SECONDS = 10.0

_STRING_FIELDS = ("user_id", "name", "dept_code", "dept_name", "role", "seclevel")
_API_V1_SPLIT_RE = re.compile(r"/api/v1(?:/|$)")


@dataclass(frozen=True)
class _CacheEntry:
    expires_at: float
    value: Optional[Dict[str, Any]]


_user_context_cache: Dict[Tuple[str, str], _CacheEntry] = {}
_emp_generations: Dict[str, int] = {}
_circuit_open_until: Dict[str, float] = {}
_loop_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[str, asyncio.Lock]] = (
    weakref.WeakKeyDictionary()
)


def _monotonic() -> float:
    return time.monotonic()


def _get_env_or_config(env_names: Tuple[str, ...], config_attr: str) -> str:
    """优先读取环境变量（空串显式生效，不回落缓存的 .env）；未设置时再读取 HubConfig。"""
    for env_name in env_names:
        val = os.getenv(env_name)
        if val is not None:
            return val.strip()
    cfg = load_config()
    raw = getattr(cfg, config_attr, None)
    return str(raw).strip() if raw is not None else ""


def _derive_rgone_base_url() -> str:
    """从 RGONE_NOTIFY_WEBHOOK_URL 自动推导 RgOne 后端根地址。"""
    raw_url = _get_env_or_config(
        ("RGONE_NOTIFY_WEBHOOK_URL", "HUB_RGONE_NOTIFY_WEBHOOK_URL"),
        "rgone_notify_webhook_url",
    )
    if not raw_url:
        return ""
    try:
        parsed = urlparse(raw_url)
    except Exception:
        return ""
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"} or not parsed.netloc:
        return ""

    path = parsed.path or ""
    parts = _API_V1_SPLIT_RE.split(path, maxsplit=1)
    prefix = parts[0].rstrip("/") if len(parts) > 1 else ""
    return f"{scheme}://{parsed.netloc}{prefix}"


def _get_internal_service_secret() -> str:
    return _get_env_or_config(("HUB_INTERNAL_SERVICE_SECRET",), "internal_service_secret")


def _is_valid_emp_no(emp_no: str) -> bool:
    if not emp_no or emp_no.lower() == "guest" or emp_no in {".", ".."}:
        return False
    if "/" in emp_no or "\\" in emp_no:
        return False
    return not any(ord(ch) < 32 or ord(ch) == 127 for ch in emp_no)


def _clean_str(val: Any) -> str:
    if val is None:
        return ""
    return str(val).strip()


def _parse_bool(val: Any, *, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        lowered = val.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off", ""}:
            return False
    return bool(val)


def _normalize_user_context(raw: Dict[str, Any]) -> Dict[str, Any]:
    normalized: Dict[str, Any] = {field: _clean_str(raw.get(field)) for field in _STRING_FIELDS}
    normalized["is_active"] = _parse_bool(raw.get("is_active"), default=False)
    return normalized


def _get_emp_lock(clean_emp_no: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    locks = _loop_locks.get(loop)
    if locks is None:
        locks = {}
        _loop_locks[loop] = locks
    lock = locks.get(clean_emp_no)
    if lock is None:
        lock = asyncio.Lock()
        locks[clean_emp_no] = lock
    return lock


def _read_cached_entry(cache_key: Tuple[str, str], now: float) -> Tuple[bool, Optional[Dict[str, Any]]]:
    entry = _user_context_cache.get(cache_key)
    if entry is None:
        return False, None
    if now >= entry.expires_at:
        _user_context_cache.pop(cache_key, None)
        return False, None
    return True, (dict(entry.value) if entry.value is not None else None)


def encode_user_context_header(user_ctx: Dict[str, Any]) -> str:
    """将员工组织画像序列化为 base64:<json> 请求头值。"""
    payload = json.dumps(user_ctx, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return "base64:" + base64.b64encode(payload).decode("ascii")


def invalidate_user_context(emp_no: str) -> None:
    """主动清除指定工号的画像缓存（含负缓存），并递增代数防止并发回写脏数据。"""
    clean_emp_no = (emp_no or "").strip()
    if not clean_emp_no:
        return
    _emp_generations[clean_emp_no] = _emp_generations.get(clean_emp_no, 0) + 1
    stale_keys = [key for key in _user_context_cache if key[1] == clean_emp_no]
    for key in stale_keys:
        _user_context_cache.pop(key, None)


def clear_user_context_cache() -> None:
    """清空全部员工画像缓存、事件循环锁及短熔断状态（主要用于测试隔离）。"""
    _user_context_cache.clear()
    _emp_generations.clear()
    _circuit_open_until.clear()
    _loop_locks.clear()


async def resolve_user_context(
    emp_no: str,
    transport: Optional[httpx.AsyncBaseTransport] = None,
) -> Optional[Dict[str, Any]]:
    """按工号从 RgOne 解析员工组织画像（带 TTL 缓存、404 负缓存与 10s 短熔断）。"""
    clean_emp_no = (emp_no or "").strip()
    if not _is_valid_emp_no(clean_emp_no):
        return None

    rgone_base = _derive_rgone_base_url()
    secret = _get_internal_service_secret()
    if not rgone_base or not secret:
        return None

    cache_key = (rgone_base, clean_emp_no)
    now = _monotonic()
    hit, cached = _read_cached_entry(cache_key, now)
    if hit:
        return cached
    if now < _circuit_open_until.get(rgone_base, 0.0):
        return None

    async with _get_emp_lock(clean_emp_no):
        now = _monotonic()
        hit, cached = _read_cached_entry(cache_key, now)
        if hit:
            return cached
        if now < _circuit_open_until.get(rgone_base, 0.0):
            return None

        start_gen = _emp_generations.get(clean_emp_no, 0)
        target_url = f"{rgone_base}/api/v1/auth/internal/employees/{quote(clean_emp_no, safe='')}"
        headers = {"X-Internal-Secret": secret, "Accept": "application/json"}
        client_kwargs: Dict[str, Any] = {
            "trust_env": False,
            "timeout": httpx.Timeout(2.0, connect=0.6),
        }
        if transport is not None:
            client_kwargs["transport"] = transport

        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                resp = await client.get(target_url, headers=headers)
        except (httpx.TimeoutException, httpx.ConnectError) as exc:
            logger.warning(
                "RgOne user context lookup failed (%s) for emp_no=%s; opening %.0fs circuit breaker",
                exc,
                clean_emp_no,
                CIRCUIT_BREAKER_COOLDOWN_SECONDS,
            )
            _circuit_open_until[rgone_base] = _monotonic() + CIRCUIT_BREAKER_COOLDOWN_SECONDS
            return None
        except Exception as exc:
            logger.warning("RgOne user context lookup error for emp_no=%s: %s", clean_emp_no, exc)
            return None

        if resp.status_code == 200:
            try:
                raw_data = resp.json()
            except Exception as exc:
                logger.warning("Invalid JSON from RgOne user context for emp_no=%s: %s", clean_emp_no, exc)
                return None
            if not isinstance(raw_data, dict):
                logger.warning("Unexpected RgOne user context payload type for emp_no=%s", clean_emp_no)
                return None

            normalized = _normalize_user_context(raw_data)
            if _emp_generations.get(clean_emp_no, 0) == start_gen:
                _user_context_cache[cache_key] = _CacheEntry(
                    expires_at=_monotonic() + POSITIVE_TTL_SECONDS,
                    value=normalized,
                )
            return dict(normalized)

        if resp.status_code == 404:
            if _emp_generations.get(clean_emp_no, 0) == start_gen:
                _user_context_cache[cache_key] = _CacheEntry(
                    expires_at=_monotonic() + NEGATIVE_TTL_SECONDS,
                    value=None,
                )
            return None

        logger.warning(
            "RgOne user context lookup returned HTTP %s for emp_no=%s",
            resp.status_code,
            clean_emp_no,
        )
        return None
