"""MCP 聚合代理 - 通过 FastMCP FastMCPProxy + mount 实现

Hub 对外表现为单一 MCP Server，对内作为多个下游 MCP Server 的 Client。

fastmcp >= 4.x 实际 API（已 probe 确认）：
  - FastMCPProxy(client)  位于 fastmcp.server.providers.proxy
  - FastMCP.mount(server: FastMCP, namespace=str)
  - FastMCP.http_app() 返回 StarletteWithLifespan（ASGI app）
"""

import base64
import ipaddress
import json
import logging
import os
from typing import Any, Dict, Optional
from urllib.parse import urlparse

from fastmcp import FastMCP, Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware.middleware import Middleware, MiddlewareContext
from fastmcp.server.providers.proxy import FastMCPProxy

from src.governance.auth import get_current_user, get_current_user_question
from src.governance.middleware import GovernanceMiddleware, current_invocation_credential_cv, resolve_tool_and_service
from src.governance.transport import evaluate_credential_transport, is_https_required_for_credentials

logger = logging.getLogger(__name__)


def _is_trusted_internal_endpoint(endpoint_url: str, service_id: str = "") -> bool:
    """判定目标端点是否位于受信任内网边界，仅用于允许透传 X-Hub-User-Question。"""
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


def _collect_schema_types(node: Any, out: set[str]) -> None:
    if not isinstance(node, dict):
        return
    schema_type = node.get("type")
    if isinstance(schema_type, str):
        out.add(schema_type)
    elif isinstance(schema_type, list):
        for item in schema_type:
            if isinstance(item, str):
                out.add(item)
    for key in ("anyOf", "oneOf", "allOf"):
        variants = node.get(key)
        if isinstance(variants, list):
            for variant in variants:
                _collect_schema_types(variant, out)


def _should_unpack_json_str(prop_schema: Any) -> bool:
    """仅当目标参数 schema 包含 array/object 且不包含 string 时才允许自动 json.loads"""
    types: set[str] = set()
    _collect_schema_types(prop_schema, types)
    return bool(types & {"array", "object"}) and "string" not in types


def coerce_tool_arguments(arguments: Any, input_schema: Any) -> Any:
    """将大模型误序列化为 JSON 字符串的 array/object 参数解包为 list/dict（解析失败原样放行）"""
    if not isinstance(arguments, dict) or not isinstance(input_schema, dict):
        return arguments
    properties = input_schema.get("properties")
    if not isinstance(properties, dict):
        return arguments

    for arg_name, arg_value in list(arguments.items()):
        if not isinstance(arg_value, str):
            continue
        prop_schema = properties.get(arg_name)
        if not _should_unpack_json_str(prop_schema):
            continue
        stripped = arg_value.strip()
        if not stripped or stripped[0] not in ("[", "{"):
            continue
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, (list, dict)):
                arguments[arg_name] = parsed
        except Exception:
            pass
    return arguments


class _JsonStringArgumentCoercionMiddleware(Middleware):
    """通用网关防呆：在转发下游 MCP 前自动解包被大模型序列化为 JSON 字符串的 array/object 入参"""

    def __init__(self, store: Optional[Any] = None) -> None:
        self.store = store

    async def on_call_tool(self, context: MiddlewareContext, call_next: Any) -> Any:
        message = context.message
        tool_name = getattr(message, "name", "")
        arguments = getattr(message, "arguments", None)
        if self.store and tool_name and isinstance(arguments, dict):
            try:
                tool_meta, _ = await resolve_tool_and_service(self.store, tool_name)
                if tool_meta and isinstance(tool_meta.input_schema, dict):
                    coerce_tool_arguments(arguments, tool_meta.input_schema)
            except Exception as exc:
                logger.debug("Argument JSON coercion skipped for %s: %s", tool_name, exc)
        return await call_next(context)


class _McpErrorBridgeMiddleware(Middleware):
    """将治理中间件抛出的 PermissionError/KeyError/RuntimeError 转为 ToolError，避免 HTTP 传输层掩蔽具体原因"""

    async def on_call_tool(self, context: MiddlewareContext, call_next: Any) -> Any:
        try:
            return await call_next(context)
        except (PermissionError, KeyError, RuntimeError) as exc:
            raise ToolError(str(exc)) from exc


class HubAggregator:
    """Hub 聚合 MCP Server

    对外表现为一个 MCP Server，对内通过 FastMCPProxy + mount 代理下游服务。
    内置 GovernanceMiddleware 实现调用审计与风险治理。
    """

    def __init__(
        self,
        hub_name: str = "AI Capability Hub",
        hub_version: str = "0.2.2",
        store: Optional[Any] = None,
    ) -> None:
        self.governance_middleware = GovernanceMiddleware(store=store)
        self._coercion_middleware = _JsonStringArgumentCoercionMiddleware(store=store)
        self.mcp = FastMCP(
            hub_name,
            version=str(hub_version),
            middleware=[_McpErrorBridgeMiddleware(), self.governance_middleware, self._coercion_middleware],
        )
        self._mounted_services: Dict[str, str] = {}  # service_id -> endpoint_url
        self._mounted_providers: Dict[str, Any] = {}

    def set_store(self, store: Any) -> None:
        self.governance_middleware.store = store
        self._coercion_middleware.store = store

    def mount_service(self, service_id: str, endpoint_url: str) -> None:
        """将一个远程 MCP Server 挂载为 Hub 的子服务

        Args:
            service_id: 服务标识，作为工具命名空间前缀（e.g. "ticm"）
            endpoint_url: 远程 MCP Server 的 Streamable HTTP 地址
        """
        # 下游独立 Client 连接，不透传前端客户端的 Authorization Token (ADR-004)
        # 若服务声明了个人凭据且当前调用已提取凭据上下文，按请求动态向下游注入受信任凭据头
        def _client_factory() -> Client:
            headers: Dict[str, str] = {}
            cred_ctx = current_invocation_credential_cv.get()
            if cred_ctx and cred_ctx.get("service_id") == service_id:
                env = os.getenv("HUB_ENV", "development").strip().lower()
                transport_eval = evaluate_credential_transport(
                    endpoint_url,
                    str(cred_ctx.get("runtime_mode") or ""),
                )
                if not transport_eval.protected:
                    if env == "production" and is_https_required_for_credentials():
                        raise PermissionError(
                            f"Security policy violation: Refusing to send credentials over unprotected transport '{endpoint_url}' in production."
                        )
                    logger.warning(
                        "Forwarding personal credentials over non-HTTPS transport: service_id=%s endpoint_url=%s (%s)",
                        service_id,
                        endpoint_url,
                        transport_eval.warning,
                    )
                headers["X-Hub-User-Id"] = str(cred_ctx["user_id"])
                headers["X-Hub-Credential-Version"] = str(cred_ctx["credential_version"])
                headers["X-Hub-User-Credentials"] = json.dumps(cred_ctx["credentials"])
            user = get_current_user()
            user_id = str(user.sub).strip() if user and user.sub else ""
            if user_id and user_id.lower() != "guest":
                headers.setdefault("X-Hub-User-Id", user_id)
            uq = (get_current_user_question() or "").strip()
            if uq and _is_trusted_internal_endpoint(endpoint_url, service_id):
                headers["X-Hub-User-Question"] = "base64:" + base64.b64encode(uq[:500].encode("utf-8")).decode("ascii")
            if headers:
                transport = StreamableHttpTransport(endpoint_url, headers=headers)
                return Client(transport)
            return Client(endpoint_url)

        # 若该 service_id 之前已挂载，先移除旧 provider，避免重复组件警告与路由冲突
        prev_provider = self._mounted_providers.pop(service_id, None)
        if prev_provider is not None and prev_provider in self.mcp.providers:
            self.mcp.providers.remove(prev_provider)

        proxy = FastMCPProxy(client_factory=_client_factory)
        before_count = len(self.mcp.providers)
        self.mcp.mount(proxy, namespace=service_id)
        if len(self.mcp.providers) > before_count:
            self._mounted_providers[service_id] = self.mcp.providers[-1]
        self._mounted_services[service_id] = endpoint_url
        logger.info("Mounted service: %s -> %s", service_id, endpoint_url)

    def get_asgi_app(self):
        """返回可挂载到 FastAPI 的 ASGI app（开启无状态 Streamable HTTP 以便网关反代与水平重启）"""
        return self.mcp.http_app(path="/", stateless_http=True)

    async def unmount_service(self, service_id: str) -> None:
        provider = self._mounted_providers.pop(service_id, None)
        if provider is not None and provider in self.mcp.providers:
            self.mcp.providers.remove(provider)
        self._mounted_services.pop(service_id, None)



def create_aggregator(
    hub_name: str = "AI Capability Hub",
    hub_version: str = "0.2.2",
    store: Optional[Any] = None,
) -> HubAggregator:
    """工厂函数：创建 HubAggregator 实例"""
    return HubAggregator(hub_name=hub_name, hub_version=hub_version, store=store)


# 向后兼容旧名称
def create_mcp_app(
    hub_name: str = "AI Capability Hub",
    hub_version: str = "0.2.2",
) -> HubAggregator:
    return create_aggregator(hub_name=hub_name, hub_version=hub_version)

