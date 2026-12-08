# -*- coding: utf-8 -*-
"""
如E查异步 HTTP 客户端：
- 全局 asyncio.Semaphore 保护下游 gunicorn 8-worker；
- 严格白名单 api_id 拦截（仅允许实测可用的只读 002xxx）；
- 进程内 TTL 缓存（优先 cachetools.TTLCache，缺失时优雅降级为内置字典 TTL）；
- 按工号每分钟滑动窗口限流；
- 9 位瞬态错误码分级退避重试（至多 1 次）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections import deque
from typing import Any

import httpx

try:
    from cachetools import TTLCache
except ImportError:
    TTLCache = None  # type: ignore[assignment]

logger = logging.getLogger("ruyicha.client")

# 严格仅允许 V1 实测可用且只读的 rgapi api_id
ALLOWED_RGAPI_IDS: frozenset[str] = frozenset(
    {
        "002001",  # 工商照面
        "002002",  # 管理人员
        "002003",  # 股东
        "002004",  # 法人对外投资
        "002005",  # 法人对外任职
        "002006",  # 分支机构
        "002007",  # 企业对外投资
        "002008",  # 工商变更
        "002009",  # 严重违法
        "002010",  # 经营异常
        "002011",  # 受益所有人
        "002023",  # 企业族谱
        "002032",  # 联合征信基础信息
        "002034",  # 联合征信变更
        "002036",  # 司法执行-企业
    }
)

_RETRY_DELAY_BY_CODE = {
    "622000002": 0.5,
    "100000148": 0.5,
    "622000140": 1.5,
}


class _SimpleTTLCache:
    def __init__(self, maxsize: int, ttl: float) -> None:
        self._maxsize = maxsize
        self._ttl = ttl
        self._store: dict[str, tuple[float, Any]] = {}

    def get(self, key: str) -> Any:
        item = self._store.get(key)
        if item is None:
            return None
        exp, val = item
        if exp <= time.monotonic():
            self._store.pop(key, None)
            return None
        return val

    def __setitem__(self, key: str, value: Any) -> None:
        if len(self._store) >= self._maxsize:
            oldest = min(self._store, key=lambda k: self._store[k][0])
            self._store.pop(oldest, None)
        self._store[key] = (time.monotonic() + self._ttl, value)

    def clear(self) -> None:
        self._store.clear()


def _make_ttl_cache(maxsize: int, ttl: float) -> Any:
    if TTLCache is not None:
        return TTLCache(maxsize=maxsize, ttl=ttl)
    return _SimpleTTLCache(maxsize=maxsize, ttl=ttl)


def _parse_int_env(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        return default
    return max(minimum, min(maximum, val))


def _parse_bool_env(name: str, default: bool = False) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def get_runtime_settings() -> dict[str, Any]:
    rgapi_base = os.getenv("RGAPI_BASE_URL", "http://127.0.0.1:8000").strip().rstrip("/")
    nsec_base = os.getenv("NSEC_BASE_URL", "").strip().rstrip("/") or rgapi_base
    return {
        "mock_mode": _parse_bool_env("MOCK_MODE", False),
        "rgapi_base_url": rgapi_base,
        "rgapi_app_id": os.getenv("RGAPI_APP_ID", "").strip(),
        "nsec_base_url": nsec_base,
        "timeout_seconds": _parse_int_env("RUYICHA_TIMEOUT_SECONDS", 15, 3, 60),
        "max_concurrency": _parse_int_env("RUYICHA_MAX_CONCURRENCY", 4, 1, 16),
        "mask_person_name": _parse_bool_env("RUYICHA_MASK_PERSON_NAME", False),
        "rate_limit_per_min": _parse_int_env("RUYICHA_RATE_LIMIT_PER_MIN", 30, 1, 600),
    }


_RGAPI_URL_REDACT_RE = re.compile(r"(/rgapi/gateway/)[^/]+(/[^/?#]+)")
_CODE_FIELD_NAMES = frozenset({"code", "respcode", "errorcode", "retcode", "status"})
_STRICT_CODE_FIELDS = frozenset({"code", "respcode", "errorcode", "retcode"})
_SUCCESS_CODE_VALUES = frozenset({"0", "000", "0000", "000000", "200", "1", "true", "ok", "success"})
_FAIL_STATUS_VALUES = frozenset({"FAIL", "FAILED", "ERROR", "FALSE"})


def _redact_url_for_log(url: str) -> str:
    path_only = url.split("?", 1)[0]
    return _RGAPI_URL_REDACT_RE.sub(r"\1***\2", path_only)


def _iter_status_fields(node: Any):
    if isinstance(node, dict):
        for k, v in node.items():
            kl = str(k).strip().lower()
            if kl in _CODE_FIELD_NAMES and not isinstance(v, (dict, list)):
                yield kl, v
            elif isinstance(v, (dict, list)):
                yield from _iter_status_fields(v)
    elif isinstance(node, list):
        for item in node:
            if isinstance(item, (dict, list)):
                yield from _iter_status_fields(item)


class RateLimitExceeded(Exception):
    """单工号触发每分钟调用配额限制。"""


class RuyichaClient:
    """带全局并发控制、分层 TTL 缓存与按工号限流的下游调用器。"""

    def __init__(self) -> None:
        self._sem_limit: int = 0
        self._sem: asyncio.Semaphore | None = None
        self._caches: dict[str, Any] = {
            "profile": _make_ttl_cache(512, 4 * 3600),     # 4h: 搜索/照面
            "relation": _make_ttl_cache(512, 2 * 3600),    # 2h: 股东/高管/投资/族谱
            "risk": _make_ttl_cache(512, 30 * 60),         # 30m: 风险/司法
        }
        self._rate_windows: dict[str, deque[float]] = {}
        self.custom_transport: httpx.AsyncBaseTransport | None = None

    def clear_caches(self) -> None:
        for cache in self._caches.values():
            cache.clear()
        self._rate_windows.clear()

    def _get_semaphore(self, limit: int) -> asyncio.Semaphore:
        if self._sem is None or self._sem_limit != limit:
            self._sem = asyncio.Semaphore(limit)
            self._sem_limit = limit
        return self._sem

    def check_rate_limit(self, user_id: str) -> None:
        settings = get_runtime_settings()
        limit = settings["rate_limit_per_min"]
        uid = (user_id or "unknown").strip() or "unknown"
        now = time.monotonic()
        win = self._rate_windows.setdefault(uid, deque())
        while win and (now - win[0]) > 60.0:
            win.popleft()
        if len(win) >= limit:
            raise RateLimitExceeded(f"当前工号 1 分钟内调用已达上限（{limit} 次/分钟），请稍后再试。")
        win.append(now)

    @staticmethod
    def _detect_retry_code(parsed: Any) -> str | None:
        if not isinstance(parsed, dict):
            return None
        for _key, val in _iter_status_fields(parsed):
            if val is None:
                continue
            code_str = str(val).strip()
            if code_str in _RETRY_DELAY_BY_CODE:
                return code_str
        return None

    @classmethod
    def _is_cacheable_response(cls, parsed: Any) -> bool:
        if not isinstance(parsed, dict) or parsed.get("flag") is False:
            return False
        if cls._detect_retry_code(parsed) is not None:
            return False
        for key_lower, val in _iter_status_fields(parsed):
            if val is None:
                continue
            val_str = str(val).strip()
            if not val_str:
                continue
            if key_lower in _STRICT_CODE_FIELDS and val_str.lower() not in _SUCCESS_CODE_VALUES:
                return False
            if key_lower == "status" and val_str.upper() in _FAIL_STATUS_VALUES:
                return False
        return True

    async def _request_json(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        cache_tier: str | None = None,
        cache_key: str | None = None,
    ) -> tuple[bool, Any, bool, str | None]:
        """返回 (ok, payload, cache_hit, error_msg)"""
        if cache_tier and cache_key:
            cached = self._caches[cache_tier].get(cache_key)
            if cached is not None:
                return True, cached, True, None

        settings = get_runtime_settings()
        sem = self._get_semaphore(settings["max_concurrency"])
        client_kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(settings["timeout_seconds"]),
            "trust_env": False,
        }
        if self.custom_transport is not None:
            client_kwargs["transport"] = self.custom_transport

        attempts = 0
        last_err = ""
        while attempts < 2:
            attempts += 1
            try:
                async with sem:
                    async with httpx.AsyncClient(**client_kwargs) as client:
                        resp = await client.request(
                            method=method.upper(),
                            url=url,
                            params=params,
                            json=json_body,
                            headers={"Accept": "application/json"},
                        )
            except httpx.TimeoutException:
                last_err = f"上游接口超时（超过 {settings['timeout_seconds']}s）"
                return False, None, False, last_err
            except httpx.HTTPError as exc:
                last_err = f"无法连接如E查上游服务（{exc.__class__.__name__}）"
                return False, None, False, last_err

            if resp.status_code >= 400:
                return False, None, False, f"上游返回异常 HTTP 状态码 {resp.status_code}"

            try:
                parsed = resp.json()
            except ValueError:
                return False, None, False, "上游返回非 JSON 响应"

            retry_code = self._detect_retry_code(parsed)
            if retry_code and attempts < 2:
                delay = _RETRY_DELAY_BY_CODE[retry_code]
                logger.warning(
                    "transient error code=%s endpoint=%s retrying after %ss",
                    retry_code,
                    _redact_url_for_log(url),
                    delay,
                )
                await asyncio.sleep(delay)
                continue

            if cache_tier and cache_key and self._is_cacheable_response(parsed):
                self._caches[cache_tier][cache_key] = parsed
            return True, parsed, False, None

        return False, None, False, last_err or "上游请求失败"

    async def call_rgapi(
        self,
        api_id: str,
        body: dict[str, Any],
        *,
        cache_tier: str = "relation",
    ) -> tuple[bool, Any, bool, str | None]:
        if api_id not in ALLOWED_RGAPI_IDS:
            return False, None, False, f"安全拦截：接口 {api_id} 不在如E查只读白名单中。"
        settings = get_runtime_settings()
        if not settings["rgapi_app_id"]:
            return False, None, False, "未配置环境变量 RGAPI_APP_ID（可在后台配置抽屉填入或开启 MOCK_MODE 联调）。"
        url = f"{settings['rgapi_base_url']}/rgapi/gateway/{settings['rgapi_app_id']}/{api_id}"
        cache_key = f"rgapi:{api_id}:{json.dumps(body, sort_keys=True, ensure_ascii=False)}"
        return await self._request_json("POST", url, json_body=body, cache_tier=cache_tier, cache_key=cache_key)

    async def call_nsec(
        self,
        rel_path: str,
        params: dict[str, Any],
        *,
        cache_tier: str = "profile",
    ) -> tuple[bool, Any, bool, str | None]:
        clean_params = {k: v for k, v in params.items() if v is not None and str(v).strip() != ""}
        if not clean_params:
            return False, None, False, "安全拦截：禁止向 nsec 发起空参数查询（防全表泄漏）。"
        settings = get_runtime_settings()
        path = rel_path if rel_path.startswith("/") else "/" + rel_path
        if not path.endswith("/"):
            path += "/"
        url = f"{settings['nsec_base_url']}{path}"
        cache_key = f"nsec:{path}:{json.dumps(clean_params, sort_keys=True, ensure_ascii=False)}"
        return await self._request_json("GET", url, params=clean_params, cache_tier=cache_tier, cache_key=cache_key)
