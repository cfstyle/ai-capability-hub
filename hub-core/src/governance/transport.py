# -*- coding: utf-8 -*-
"""个人凭据传输安全评估与策略判断"""

from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass
from urllib.parse import urlparse

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_INSECURE_HTTP_WARNING = (
    "当前目标端点使用明文 HTTP 传输个人凭据，仅建议在受信任的内网隔离环境中使用，生产建议升级为 HTTPS"
)


@dataclass(frozen=True)
class CredentialTransportEvaluation:
    """个人凭据传输路径安全评估结果。"""

    protected: bool
    warning: str = ""


def is_https_required_for_credentials() -> bool:
    """是否强制要求生产环境通过受保护传输发送个人凭据（默认 False）。"""
    raw = os.getenv("HUB_REQUIRE_HTTPS_FOR_CREDENTIALS", "false").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def evaluate_credential_transport(endpoint_url: str, runtime_mode: str = "") -> CredentialTransportEvaluation:
    """评估目标端点在当前运行模式下的个人凭据传输安全性。

    - https:// -> 安全 (protected=True, warning="")
    - runtime_mode == "managed_process" 且 http://127.0.0.1|localhost|::1 -> 本机回环安全 (protected=True, warning="")
    - 其他 http:// 或非加密协议 -> 非加密传输 (protected=False, warning=...)
    """
    parsed = urlparse((endpoint_url or "").strip())
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    mode = (runtime_mode or "").strip().lower()

    if scheme == "https":
        return CredentialTransportEvaluation(protected=True, warning="")
    if mode == "managed_process" and scheme == "http" and host in _LOOPBACK_HOSTS:
        return CredentialTransportEvaluation(protected=True, warning="")
    return CredentialTransportEvaluation(protected=False, warning=_INSECURE_HTTP_WARNING)


def _is_trusted_internal_endpoint(
    endpoint_url: str,
    service_id: str = "",
    *,
    honor_user_question_allowlist: bool = True,
) -> bool:
    """判定目标端点是否位于受信任内网边界，控制敏感请求头透传。"""
    if honor_user_question_allowlist:
        allowlist_raw = os.getenv("HUB_USER_QUESTION_HEADER_ALLOWLIST", "")
        allowlist = {item.strip() for item in allowlist_raw.split(",") if item.strip()}
        if "*" in allowlist or (service_id and service_id in allowlist):
            return True

    try:
        host = (urlparse((endpoint_url or "").strip()).hostname or "").strip().lower()
    except Exception:
        return False
    if not host:
        return False

    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return host == "localhost" or ("." not in host and ":" not in host)

    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr.is_loopback or (addr.is_private and not addr.is_link_local and not addr.is_unspecified)
