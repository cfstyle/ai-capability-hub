"""AI Capability Hub - Core Entry Point

同时挂载 FastAPI 管理 API 和 FastMCP 聚合 MCP Server。
"""

import asyncio
import base64
import logging
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI

from starlette.types import ASGIApp, Receive, Scope, Send
from urllib.parse import parse_qs, unquote, urlparse

from src.api.portal import portal_router
from src.api.router import (
    _apply_manifest_tool_overrides, _load_service_manifest, api_router, discover_tools, restart_managed_service,
    sync_builtin_services,
)
from src.config import load_config
from src.gateway.aggregator import create_aggregator
from src.gateway.plugin_manager import plugin_manager
from src.governance.auth import (
    TokenPayload,
    current_client_ip_cv,
    current_user_cv,
    current_user_question_cv,
    verify_token,
)
from src.registry.models import RegisteredService, ServiceCredentialSchema, ServiceRegistration, ServiceStatus
from src.registry.store import RegistryStore

logger = logging.getLogger(__name__)


def _load_upstream_manifest(service_id: str) -> Optional[dict]:
    """查找并解析上游内置服务目录中的 manifest.json（优先 services/{service_id}-mcp）"""
    import json

    candidates = [
        plugin_manager.services_dir / f"{service_id}-mcp" / "manifest.json",
        plugin_manager.services_dir / service_id / "manifest.json",
    ]
    for path in candidates:
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except Exception as exc:
                logger.warning("Failed to parse upstream manifest at %s: %s", path, exc)
    return None


class AuthContextMiddleware:
    """从 Authorization Header 或 ?token= 查询参数中提取 Bearer Token 并注入 current_user_cv"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    @staticmethod
    async def _send_unauthorized(send: Send, detail: str) -> None:
        import json

        body = json.dumps({"detail": detail}, ensure_ascii=False).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"application/json; charset=utf-8"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        })
        await send({
            "type": "http.response.body",
            "body": body,
        })

    @staticmethod
    def _extract_client_ip(scope: Scope) -> str:
        header_map = {k.lower(): v.decode("latin1").strip() for k, v in scope.get("headers", [])}
        xff = header_map.get(b"x-forwarded-for", "")
        if xff:
            first_ip = xff.split(",")[0].strip()
            if first_ip:
                return first_ip
        x_real_ip = header_map.get(b"x-real-ip", "").strip()
        if x_real_ip:
            return x_real_ip
        client = scope.get("client")
        if isinstance(client, (list, tuple)) and client and client[0]:
            return str(client[0])
        return ""

    @staticmethod
    def _extract_user_question(scope: Scope) -> str:
        for key, val in scope.get("headers", []):
            if key.lower() == b"x-hub-user-question":
                try:
                    raw = val.decode("utf-8")
                except UnicodeDecodeError:
                    raw = val.decode("latin1", errors="replace")
                raw = raw.strip()
                if not raw:
                    return ""
                if raw.lower().startswith("base64:"):
                    b64_part = raw[7:].strip()
                    try:
                        decoded = base64.b64decode(b64_part).decode("utf-8", errors="replace")
                        return decoded.strip()[:1000]
                    except Exception:
                        return ""
                return unquote(raw).strip()[:1000]
        return ""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket"):
            client_ip = self._extract_client_ip(scope)
            user_question = self._extract_user_question(scope)
            ip_token = current_client_ip_cv.set(client_ip)
            q_token = current_user_question_cv.set(user_question)
            try:
                token = None
                for key, val in scope.get("headers", []):
                    if key.lower() == b"authorization":
                        raw_val = val.decode("latin1").strip()
                        if raw_val.lower().startswith("bearer "):
                            token = raw_val[7:].strip()
                        elif raw_val:
                            token = raw_val
                        break

                if not token:
                    query_string = scope.get("query_string", b"").decode("latin1")
                    if query_string:
                        params = parse_qs(query_string)
                        if "token" in params and params["token"]:
                            token = params["token"][0]

                path = scope.get("path", "")
                user_payload = None
                token_error: Optional[str] = None
                if token:
                    try:
                        user_payload = verify_token(token)
                    except Exception as exc:
                        logger.debug("Token verify note: %s", exc)
                        token_error = "凭证无效或已过期"

                    if user_payload is not None:
                        fastapi_app = scope.get("app")
                        store = getattr(getattr(fastapi_app, "state", None), "store", None)
                        if store is not None and await store.is_token_revoked(user_payload.sub, user_payload.iat):
                            token_error = "用户账号已停用或凭证已被吊销"
                            user_payload = None

                # 已被吊销或显式携带无效凭证访问 /mcp 时，绝不降级为 guest 逃逸 L0 限制
                if token_error and scope["type"] == "http":
                    if token_error == "用户账号已停用或凭证已被吊销" or path.startswith("/mcp"):
                        await self._send_unauthorized(send, token_error)
                        return

                if not user_payload:
                    user_payload = TokenPayload(
                        sub="guest",
                        client_id="anonymous",
                        scopes=["hub:services:read", "hub:tools:call"],
                        exp=0,
                    )

                reset_token = current_user_cv.set(user_payload)
                try:
                    await self.app(scope, receive, send)
                finally:
                    current_user_cv.reset(reset_token)
            finally:
                current_user_question_cv.reset(q_token)
                current_client_ip_cv.reset(ip_token)
        else:
            await self.app(scope, receive, send)


def build_app() -> FastAPI:
    load_config.cache_clear()
    config = load_config()
    logging.basicConfig(level=getattr(logging, config.log_level.upper(), logging.INFO))

    # 1. 初始化 DB 存储
    db_file = config.database_url.replace("sqlite:///", "")
    store = RegistryStore(db_file)

    # 2. 初始化 HubAggregator
    aggregator = create_aggregator(config.hub_name, config.hub_version, store=store)

    # 3. 获取 FastMCP ASGI app
    mcp_asgi = aggregator.get_asgi_app()

    # 4. 组合 FastAPI 与 FastMCP 的 lifespan
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logger.info("Hub Core starting... database at %s", db_file)
        app.state.aggregator = aggregator
        app.state.config = config
        app.state.store = store

        # 初始化数据库表结构
        await store.init_db()

        handled_builtin_ids = set()
        if config.auto_sync_builtin_services:
            summary = await sync_builtin_services(store, aggregator, config)
            handled_builtin_ids.update(summary["synced"])
            handled_builtin_ids.update(
                item["service_id"] for item in summary["skipped"] + summary["failed"]
                if item["service_id"] and item["reason"] != "目录不存在"
            )

        # 加载并自动同步初始 upstream_services 到数据库与聚合代理
        for svc in config.upstream_services:
            if svc.enabled and svc.service_id not in handled_builtin_ids:
                manifest = _load_upstream_manifest(svc.service_id)
                manifest_cred_schema: Optional[ServiceCredentialSchema] = None
                if manifest and isinstance(manifest.get("credential_schema"), dict):
                    try:
                        manifest_cred_schema = ServiceCredentialSchema(**manifest["credential_schema"])
                    except Exception as cred_exc:
                        logger.warning(
                            "Invalid credential_schema in manifest for %s: %s",
                            svc.service_id,
                            cred_exc,
                        )

                existing = await store.get_service(svc.service_id)
                if existing and existing.runtime_mode == "managed_process":
                    continue
                if not existing:
                    reg = ServiceRegistration(
                        service_id=svc.service_id,
                        name=(manifest.get("name") if manifest else None)
                        or f"{svc.service_id.upper()} MCP Server",
                        version=str((manifest.get("version") if manifest else None) or "1.0.0"),
                        endpoint_url=svc.endpoint_url,
                        description=(manifest.get("description") if manifest else None)
                        or f"Auto-configured upstream service {svc.service_id}",
                        owner=(manifest.get("author") if manifest else None) or "",
                        credential_schema=manifest_cred_schema,
                        admin_extension=(
                            str(manifest["admin_extension"]).strip()
                            if manifest
                            and isinstance(manifest.get("admin_extension"), str)
                            and manifest["admin_extension"].strip()
                            else None
                        ),
                    )
                    await store.register_service(reg)
                    discovered_saved = False
                    try:
                        tools = await discover_tools(svc.endpoint_url, svc.service_id)
                        if tools:
                            if manifest:
                                _apply_manifest_tool_overrides(tools, manifest)
                            await store.save_tools(svc.service_id, tools)
                            discovered_saved = True
                    except Exception as disc_exc:
                        logger.warning("Startup discover_tools for %s: %s", svc.service_id, disc_exc)
                    if not discovered_saved and manifest and manifest.get("tools"):
                        await store.sync_service_manifest_defaults(
                            svc.service_id,
                            credential_schema=manifest_cred_schema,
                            manifest_tools=manifest.get("tools"),
                            manifest_meta=manifest,
                        )
                elif manifest:
                    await store.sync_service_manifest_defaults(
                        svc.service_id,
                        credential_schema=manifest_cred_schema,
                        manifest_tools=manifest.get("tools"),
                        manifest_meta=manifest,
                    )

                try:
                    aggregator.mount_service(svc.service_id, svc.endpoint_url)
                except Exception as exc:
                    logger.warning("Startup mount for %s: %s", svc.service_id, exc)

        # Recreate managed subprocesses before exposing their tools.
        recovery_slots = asyncio.Semaphore(4)
        configured_upstreams = {upstream.service_id for upstream in config.upstream_services}

        async def restore_service(service: RegisteredService) -> None:
            async with recovery_slots, plugin_manager.service_lock(service.id):
                try:
                    if service.runtime_mode == "remote" and service.id not in configured_upstreams:
                        endpoint = urlparse(service.endpoint_url)
                        if endpoint.hostname == "127.0.0.1" and endpoint.path == "/mcp":
                            directory = plugin_manager.service_directory(service.id)
                            if (directory / ".pid").is_file() and (directory / "server.py").is_file():
                                manifest = _load_service_manifest(service.id)
                                if manifest:
                                    await store.adopt_legacy_managed_service(
                                        service.id, plugin_manager.parse_env_schema(manifest)
                                    )
                                    service = await store.get_service(service.id) or service
                    if service.runtime_mode == "managed_process":
                        if service.status != ServiceStatus.INACTIVE:
                            await restart_managed_service(store, aggregator, service)
                    elif service.status == ServiceStatus.ACTIVE and service.id not in aggregator._mounted_services:
                        aggregator.mount_service(service.id, service.endpoint_url)
                except Exception as exc:
                    logger.warning("Startup restore failed for %s (%s)", service.id, type(exc).__name__)
                    if service.status != ServiceStatus.INACTIVE:
                        await store.update_service_status(service.id, ServiceStatus.DEGRADED)

        try:
            await asyncio.gather(*(restore_service(service) for service in await store.list_services()
                                   if service.id not in handled_builtin_ids))
            async with mcp_asgi.lifespan(mcp_asgi):
                logger.info("Hub Core ready. MCP endpoint: %s", config.mcp_endpoint_path)
                yield
        finally:
            await asyncio.to_thread(plugin_manager.stop_all_services)
            logger.info("Hub Core shutting down...")

    fastapi_app = FastAPI(
        title=config.hub_name,
        version=config.hub_version,
        lifespan=lifespan,
    )
    fastapi_app.add_middleware(AuthContextMiddleware)

    # 5. 管理 REST API 与公开能力门户 REST API
    fastapi_app.include_router(api_router, prefix="/api/v1")
    fastapi_app.include_router(portal_router, prefix="/api/v1")

    # 6. MCP Streamable HTTP 端点挂载
    fastapi_app.mount(config.mcp_endpoint_path, mcp_asgi)

    @fastapi_app.get("/healthz")
    async def healthz():
        """存活探针"""
        return {"status": "ok"}

    @fastapi_app.get("/readyz")
    async def readyz():
        """就绪探针 (ADR-009)"""
        try:
            # 校验数据库可用性
            await store.list_services()
            return {"status": "ready"}
        except Exception as exc:
            logger.error("Ready probe failed due to database error: %s", exc)
            from fastapi.responses import JSONResponse
            return JSONResponse(
                status_code=503,
                content={"status": "degraded", "error": str(exc)},
            )

    return fastapi_app


app = build_app()
