"""管理 REST API 路由

提供服务注册、查询、工具列表等管理接口。
所有路由需要 admin 认证（ADR-009）。
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import re
import time
from typing import Any, Dict, List, Literal, Optional
from urllib.parse import urlparse

from cryptography.fernet import InvalidToken
from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import StreamingResponse
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from pydantic import BaseModel, ValidationError

from src.config import HubConfig
from src.gateway.aggregator import HubAggregator
from src.gateway.plugin_manager import plugin_manager, PluginValidationError
from src.governance.auth import get_current_client_ip
from src.governance.crypto import get_fernet
from src.governance.middleware import desensitize_params
from src.governance.notify import dispatch_permission_notify
from src.governance.transport import (
    _is_trusted_internal_endpoint,
    evaluate_credential_transport,
    is_https_required_for_credentials,
)
from src.governance.user_context import (
    encode_user_context_header,
    invalidate_user_context,
    resolve_user_context,
)
from src.registry.models import (
    AdminGrantCreateRequest,
    AdminGrantItem,
    AdminGrantListResponse,
    CredentialTrustUpdate,
    InvocationLogItem,
    PermissionRequest,
    PermissionRequestReview,
    PermissionRequestStatus,
    RegisteredService,
    RegisteredTool,
    ServiceMetadataUpdate,
    ServiceEnvConfigResponse,
    ServiceEnvUpdateRequest,
    ServiceRestartResponse,
    ServiceRegistration,
    ServiceStatus,
    ToolPolicyUpdate,
    ToolRiskLevel,
    UserPermissionsOverview,
)
from src.registry.store import RegistryStore

logger = logging.getLogger(__name__)

api_router = APIRouter(tags=["admin"])


# --- 依赖注入 ---


async def _verify_admin_or_scopes(
    request: Request,
    x_api_key: Optional[str],
    x_admin_key: Optional[str],
    authorization: Optional[str],
    allowed_scopes: tuple[str, ...],
) -> str:
    """内部共用鉴权逻辑：支持允许范围内 JWT scope 或静态 Admin API Key"""
    from src.config import settings
    from src.governance.auth import verify_token

    config = getattr(request.app.state, "config", None)
    store = getattr(request.app.state, "store", None)
    expected_keys = {
        getattr(config, "admin_api_key", None),
        getattr(settings, "admin_api_key", None),
    }
    expected_keys.discard(None)
    expected_keys.discard("")

    provided_key = x_api_key or x_admin_key
    admin_identity: Optional[str] = None
    bearer_attempted = False

    if authorization and authorization.lower().startswith("bearer "):
        bearer_attempted = True
        bearer_val = authorization.split(" ", 1)[1].strip()
        try:
            payload = verify_token(bearer_val)
            if any(sc in payload.scopes for sc in allowed_scopes):
                if store is not None and await store.is_token_revoked(payload.sub, payload.iat):
                    raise HTTPException(status_code=401, detail="Admin token has been revoked")
                admin_identity = payload.sub
            else:
                scope_label = " or ".join(allowed_scopes)
                raise HTTPException(
                    status_code=403,
                    detail=f"Insufficient permissions: {scope_label} scope required",
                )
        except HTTPException:
            raise
        except Exception:
            pass
        if not provided_key:
            provided_key = bearer_val

    if admin_identity:
        return admin_identity

    # 未走通 JWT 时：若仅携带了无效 Bearer 且系统未启用静态 Key，直接返回 401
    if not expected_keys:
        if bearer_attempted:
            raise HTTPException(status_code=401, detail="Invalid or untrusted admin bearer token")
        raise HTTPException(
            status_code=503,
            detail="Admin API key is not configured on server. Management requests are disabled.",
        )

    if not provided_key:
        raise HTTPException(status_code=401, detail="Missing admin authentication")

    if provided_key not in expected_keys:
        raise HTTPException(status_code=403, detail="Invalid admin API key")

    return request.headers.get("X-Admin-User") or "admin"


async def verify_admin(
    request: Request,
    x_api_key: Optional[str] = Header(None, alias="X-API-Key"),
    x_admin_key: Optional[str] = Header(None, alias="X-Admin-Key"),
    authorization: Optional[str] = Header(None),
) -> str:
    """验证管理员身份 (ADR-009)

    优先支持受信任的管理员 JWT（带 hub:admin scope 且未被吊销），同时兼容 X-API-Key / X-Admin-Key。
    """
    return await _verify_admin_or_scopes(
        request, x_api_key, x_admin_key, authorization, ("hub:admin",)
    )


async def verify_audit_or_admin(
    request: Request,
    x_api_key: Optional[str] = Header(None, alias="X-API-Key"),
    x_admin_key: Optional[str] = Header(None, alias="X-Admin-Key"),
    authorization: Optional[str] = Header(None),
) -> str:
    """验证审计员或管理员身份（仅用于只读审计日志与统计聚合接口）"""
    return await _verify_admin_or_scopes(
        request, x_api_key, x_admin_key, authorization, ("hub:admin", "hub:audit")
    )


async def verify_internal_secret(
    request: Request,
    x_internal_secret: Optional[str] = Header(None, alias="X-Internal-Secret"),
) -> None:
    """校验来自 RgOne 后端的内部服务调用密钥"""
    import os
    from hmac import compare_digest
    from src.config import settings

    config = getattr(request.app.state, "config", None)
    expected = (
        os.getenv("HUB_INTERNAL_SERVICE_SECRET")
        or getattr(config, "internal_service_secret", None)
        or getattr(settings, "internal_service_secret", None)
        or ""
    ).strip()
    if not expected:
        raise HTTPException(status_code=503, detail="Internal service secret is not configured")
    if not x_internal_secret or not compare_digest(x_internal_secret.strip(), expected):
        raise HTTPException(status_code=403, detail="Invalid internal service secret")


def get_store(request: Request) -> RegistryStore:
    store = getattr(request.app.state, "store", None)
    if not store:
        raise HTTPException(status_code=503, detail="RegistryStore is not initialized")
    return store


def get_aggregator(request: Request) -> HubAggregator:
    aggregator = getattr(request.app.state, "aggregator", None)
    if not aggregator:
        raise HTTPException(status_code=503, detail="HubAggregator is not initialized")
    return aggregator


def infer_tool_risk(name: str, desc: str) -> tuple[ToolRiskLevel, bool]:
    """根据工具名称与描述自动推断风险等级 (ADR-005)"""
    lower = f"{name} {desc}".lower()
    if any(k in lower for k in ["delete", "drop", "destroy", "shutdown", "kill", "purge", "revoke"]):
        return ToolRiskLevel.L3, True
    if any(k in lower for k in ["send", "create", "update", "transfer", "submit", "pay", "write", "post"]):
        return ToolRiskLevel.L2, True
    if any(k in lower for k in ["draft", "temp", "calculate", "analyze", "estimate"]):
        return ToolRiskLevel.L1, False
    return ToolRiskLevel.L0, False


class UpdateServiceStatusRequest(BaseModel):
    """更新服务状态请求"""
    status: ServiceStatus


def validate_endpoint_url(url: str) -> None:
    """校验下游 MCP 服务地址的合法性与协议安全范围"""
    if not url:
        raise HTTPException(status_code=400, detail="Service endpoint URL cannot be empty")
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid URL scheme '{parsed.scheme}'. Only 'http' and 'https' are allowed for MCP services.",
        )
    if not parsed.netloc:
        raise HTTPException(status_code=400, detail="Invalid service endpoint URL: missing host")


_service_refresh_locks: Dict[str, asyncio.Lock] = {}
_refresh_lock_mutex = asyncio.Lock()


async def _get_service_lock(service_id: str) -> asyncio.Lock:
    async with _refresh_lock_mutex:
        if service_id not in _service_refresh_locks:
            _service_refresh_locks[service_id] = asyncio.Lock()
        return _service_refresh_locks[service_id]


async def discover_tools(endpoint_url: str, service_id: str) -> List[RegisteredTool]:
    """主动连接下游 MCP Server 拉取 tools/list 进行工具发现 (ADR-005)

    发现失败抛出异常，绝不静默返回空数组，避免误删目录。
    """
    validate_endpoint_url(endpoint_url)
    try:
        async with Client(endpoint_url) as client:
            tools = await client.list_tools()
            discovered = []
            for t in tools:
                name = t.name
                desc = t.description or ""
                # fastmcp 4.x / MCP SDK v2
                schema = getattr(t, "input_schema", None) or getattr(t, "inputSchema", None) or getattr(t, "parameters", None) or {}
                if hasattr(schema, "model_dump"):
                    schema = schema.model_dump()
                elif hasattr(schema, "dict"):
                    schema = schema.dict()

                risk_lvl, req_confirm = infer_tool_risk(name, desc)
                t_meta = getattr(t, "meta", None) or {}
                if not isinstance(t_meta, dict):
                    t_meta = {}
                declared_risk = t_meta.get("risk_level")
                if declared_risk in [ToolRiskLevel.L0, ToolRiskLevel.L1, ToolRiskLevel.L2, ToolRiskLevel.L3]:
                    risk_lvl = ToolRiskLevel(declared_risk)
                    req_confirm = risk_lvl in (ToolRiskLevel.L2, ToolRiskLevel.L3)
                has_explicit_creds = "requires_credentials" in t_meta
                req_creds = bool(t_meta.get("requires_credentials", False)) if has_explicit_creds else False
                req_creds_explicit = bool(t_meta.get("requires_credentials")) if has_explicit_creds else None

                discovered.append(
                    RegisteredTool(
                        service_id=service_id,
                        name=name,
                        description=desc,
                        input_schema=schema if isinstance(schema, dict) else {},
                        risk_level=risk_lvl,
                        requires_confirmation=req_confirm,
                        requires_credentials=req_creds,
                        requires_credentials_explicit=req_creds_explicit,
                    )
                )
            return discovered
    except Exception as exc:
        logger.warning("Tool discovery failed for %s (%s): %s", service_id, endpoint_url, exc)
        raise RuntimeError(f"Tool discovery failed for {service_id} at '{endpoint_url}': {exc}")



def _apply_manifest_tool_overrides(tools: List[RegisteredTool], manifest: Dict[str, Any]) -> None:
    """按声明优先级合并 manifest.json 工具元数据（manifest 显式声明 > MCP tool meta > 库内旧值）"""
    service_id = str(manifest.get("service_id") or "").strip()
    manifest_tool_map: Dict[str, Dict[str, Any]] = {}
    for t in manifest.get("tools", []):
        if isinstance(t, dict) and t.get("name"):
            raw_name = str(t["name"]).strip()
            manifest_tool_map[raw_name] = t
            if service_id and raw_name.startswith(f"{service_id}__"):
                manifest_tool_map[raw_name[len(service_id) + 2 :]] = t

    for tool in tools:
        candidates = [tool.name, f"{tool.service_id}__{tool.name}"]
        if tool.name.startswith(f"{tool.service_id}__"):
            candidates.append(tool.name[len(tool.service_id) + 2 :])
        m_tool = next((manifest_tool_map[k] for k in candidates if k in manifest_tool_map), None)
        if m_tool:
            declared_risk = m_tool.get("risk_level")
            if declared_risk in [ToolRiskLevel.L0, ToolRiskLevel.L1, ToolRiskLevel.L2, ToolRiskLevel.L3]:
                tool.risk_level = ToolRiskLevel(declared_risk)
                if declared_risk in [ToolRiskLevel.L2, ToolRiskLevel.L3]:
                    tool.requires_confirmation = True
            if "requires_credentials" in m_tool:
                val = bool(m_tool.get("requires_credentials"))
                tool.requires_credentials = val
                tool.requires_credentials_explicit = val


def _load_service_manifest(service_id: str) -> Optional[Dict[str, Any]]:
    """读取已发布插件本地落地目录中的 manifest.json（若存在）"""
    import json
    manifest_path = plugin_manager.services_dir / service_id / "manifest.json"
    if not manifest_path.exists():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception as exc:
        logger.warning("Failed to parse manifest for %s: %s", service_id, exc)
        return None


def _attach_admin_extension(svc: RegisteredService) -> RegisteredService:
    """若 DB 未记录 admin_extension，兜底从本地 manifest.json 读取（保持向后兼容）。"""
    if svc.admin_extension:
        return svc
    manifest = _load_service_manifest(svc.id)
    if manifest:
        ext = manifest.get("admin_extension")
        if isinstance(ext, str) and ext.strip():
            return svc.model_copy(update={"admin_extension": ext.strip()})
    return svc


def _env_request_error(exc: Exception) -> HTTPException:
    if isinstance(exc, KeyError):
        return HTTPException(status_code=404, detail="服务不存在")
    if isinstance(exc, ValidationError):
        return HTTPException(status_code=422, detail="环境变量请求格式无效")
    if isinstance(exc, ValueError):
        return HTTPException(status_code=422, detail=str(exc))
    return HTTPException(status_code=503, detail="无法加密或读取服务配置，请核对 Hub 加密密钥")


async def restart_managed_service(
    store: RegistryStore, aggregator: HubAggregator, service: RegisteredService
) -> ServiceRestartResponse:
    """调用者持有服务锁。成功探活、发现并挂载后再登记生效版本。"""
    def result(current: RegisteredService, success: bool, message: str) -> ServiceRestartResponse:
        return ServiceRestartResponse(
            service_id=current.id, success=success, status=current.status, endpoint_url=current.endpoint_url,
            applied_env_config_version=current.applied_env_config_version, needs_restart=current.needs_restart,
            message=message,
        )

    async def degraded(message: str) -> ServiceRestartResponse:
        await aggregator.unmount_service(service.id)
        await store.update_downstream_status(service.id, "unavailable", message)
        changed = await store.update_service_status(service.id, ServiceStatus.DEGRADED)
        return result(changed or service, False, message)

    if service.runtime_mode != "managed_process":
        return result(service, False, "远程服务须在部署端重启")

    try:
        directory = plugin_manager.service_directory(service.id)
        version, values, secrets = await store.get_service_runtime_env(service.id)
    except ValueError as exc:
        message = str(exc)
        if plugin_manager.is_service_running(service.id):
            return result(service, False, message)
        return await degraded(message)
    except Exception:
        message = "无法读取服务运行配置，请核对 Hub 加密密钥"
        if plugin_manager.is_service_running(service.id):
            return result(service, False, message)
        return await degraded(message)

    phase = "start"
    try:
        old_endpoint = urlparse(service.endpoint_url)
        preferred_port = old_endpoint.port if old_endpoint.hostname == "127.0.0.1" and old_endpoint.port != 1 else None
        endpoint, _pid = await plugin_manager.start_service_process(
            service.id, directory, allocated_port=preferred_port, env_values=values,
            env_keys={field.key for field in service.env_schema}, contains_secrets=secrets,
        )
        phase = "discover"
        tools = await asyncio.wait_for(discover_tools(endpoint, service.id), timeout=15)
        manifest = _load_service_manifest(service.id)
        if manifest:
            _apply_manifest_tool_overrides(tools, manifest)
        await store.save_tools(service.id, tools, preserve_policies=True)
        phase = "apply"
        aggregator.mount_service(service.id, endpoint)
        applied = await store.record_managed_restart(service.id, endpoint, version)
        return result(applied, True, "运行配置已生效")
    except asyncio.CancelledError:
        await asyncio.to_thread(plugin_manager.stop_service, service.id)
        await aggregator.unmount_service(service.id)
        raise
    except Exception as exc:
        logger.warning("Managed plugin %s restart failed during %s (%s)", service.id, phase, type(exc).__name__)
        await asyncio.to_thread(plugin_manager.stop_service, service.id)
        detail = str(exc).strip() if phase == "start" and isinstance(exc, RuntimeError) and str(exc).startswith("插件进程启动后退出") else ""
        msg = f"{detail}（配置已保留，可调整后重试）" if detail else "插件启动或工具发现失败，配置已保留，可调整后重试"
        return await degraded(msg)


async def sync_builtin_services(store: RegistryStore, aggregator: HubAggregator, config: HubConfig) -> Dict[str, Any]:
    """Synchronize only explicitly enabled official MCP directories."""
    import json

    summary: Dict[str, Any] = {"synced": [], "skipped": [], "failed": []}
    try:
        whitelist = json.loads((plugin_manager.services_dir / "builtin-services.json").read_text(encoding="utf-8"))
        entries = whitelist["services"]
        if not isinstance(entries, list):
            raise ValueError("services must be an array")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logger.warning("Builtin MCP whitelist unavailable (%s)", type(exc).__name__)
        summary["failed"].append({"service_id": None, "reason": "白名单无法读取"})
        return summary

    override = {item.strip() for item in (config.builtin_services_override or "").split(",") if item.strip()}
    seen = set()
    for entry in entries:
        service_id = entry.get("service_id") if isinstance(entry, dict) else None
        if not isinstance(service_id, str):
            summary["failed"].append({"service_id": None, "reason": "白名单条目缺少服务 ID"})
            continue
        if service_id in seen or entry.get("enabled") is not True or (override and service_id not in override):
            logger.info("Skipping excluded builtin MCP %s", service_id)
            continue
        seen.add(service_id)
        async with plugin_manager.service_lock(service_id):
            existing = None
            directory_found = False
            try:
                directory = plugin_manager.service_directory(service_id)
                if not directory.is_dir():
                    logger.warning("Builtin MCP directory missing: %s", service_id)
                    summary["skipped"].append({"service_id": service_id, "reason": "目录不存在"})
                    continue
                directory_found = True
                existing = await store.get_service(service_id)
                info = plugin_manager.inspect_plugin_dir(directory)
                if info["service_id"] != service_id:
                    raise PluginValidationError("manifest 服务 ID 与白名单不匹配")
                manifest = info["manifest"]
                inactive = existing is not None and existing.status == ServiceStatus.INACTIVE
                manifest_examples = (
                    [str(x) for x in manifest["usage_examples"] if isinstance(x, str) and x.strip()]
                    if isinstance(manifest.get("usage_examples"), list)
                    else []
                )
                existing_overrides = (
                    existing.model_dump(include={"auth_mode", "auth_label", "auth_guide", "auth_entry_url", "usage_examples"})
                    if existing
                    else {}
                )
                if not existing_overrides.get("usage_examples") and manifest_examples:
                    existing_overrides["usage_examples"] = manifest_examples
                registration = ServiceRegistration(
                    service_id=service_id, name=info["name"], description=info["description"],
                    version=str(info["version"]), endpoint_url=existing.endpoint_url if existing else "http://127.0.0.1:1/mcp",
                    owner=entry.get("owner", info["author"]), category=entry.get("category", "自研业务"),
                    runtime_mode=existing.runtime_mode if inactive else "managed_process",
                    credential_schema=manifest.get("credential_schema"), env_schema=info["env_schema"],
                    admin_extension=(
                        str(manifest["admin_extension"]).strip()
                        if isinstance(manifest.get("admin_extension"), str) and manifest["admin_extension"].strip()
                        else None
                    ),
                    **existing_overrides,
                )
                metadata = registration.model_dump(exclude={"service_id", "trusted_credential_recipient"})
                changed = existing is None or any(getattr(existing, key) != getattr(registration, key) for key in metadata)
                current = await store.register_service(registration) if changed else existing
                if inactive:
                    summary["skipped"].append({"service_id": service_id, "reason": "管理员已停用"})
                    continue
                if (
                    not changed and current.status == ServiceStatus.ACTIVE and not current.needs_restart
                    and plugin_manager.is_service_running(service_id)
                    and aggregator._mounted_services.get(service_id) == current.endpoint_url
                ):
                    summary["skipped"].append({"service_id": service_id, "reason": "已同步"})
                    continue
                result = await restart_managed_service(store, aggregator, current)
                if not result.success:
                    if result.status != ServiceStatus.DEGRADED:
                        await store.update_service_status(service_id, ServiceStatus.DEGRADED)
                    summary["failed"].append({"service_id": service_id, "reason": result.message})
                    continue
                summary["synced"].append(service_id)
            except Exception as exc:
                logger.warning("Builtin MCP %s sync failed (%s)", service_id, type(exc).__name__)
                summary["failed"].append({"service_id": service_id, "reason": type(exc).__name__})
                if not directory_found or (existing and existing.status == ServiceStatus.INACTIVE):
                    continue
                try:
                    if not existing:
                        await store.register_service(ServiceRegistration(
                            service_id=service_id, name=service_id, runtime_mode="managed_process",
                            endpoint_url="http://127.0.0.1:1/mcp",
                        ))
                    await asyncio.to_thread(plugin_manager.stop_service, service_id)
                    await aggregator.unmount_service(service_id)
                    await store.update_service_status(service_id, ServiceStatus.DEGRADED)
                except Exception:
                    logger.exception("Unable to record builtin MCP failure for %s", service_id)
    return summary


@api_router.post("/services/sync-builtin", summary="同步官方内置 MCP 服务")
async def sync_builtin_services_endpoint(request: Request, _admin: str = Depends(verify_admin)) -> Dict[str, Any]:
    from src.config import load_config

    config = getattr(request.app.state, "config", None) or load_config()
    return await sync_builtin_services(get_store(request), get_aggregator(request), config)


# --- 插件自助发布路由 ---


@api_router.get(
    "/plugins/template/download",
    summary="下载标准 MCP 插件脚手架 ZIP 模板",
)
async def download_plugin_template(
    _admin: str = Depends(verify_admin),
):
    """供开发者一键下载符合规范的 demo 脚手架（包含 manifest.json, server.py, agent.md 等）"""
    try:
        buf = plugin_manager.generate_demo_template_zip()
        return StreamingResponse(
            buf,
            media_type="application/zip",
            headers={"Content-Disposition": 'attachment; filename="python-mcp-demo.zip"'},
        )
    except Exception as exc:
        logger.exception("Failed to generate demo template zip: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


@api_router.post(
    "/plugins/inspect",
    summary="预检上传的 MCP 插件压缩包",
)
async def inspect_plugin(
    file: UploadFile = File(..., description="MCP 插件 ZIP 压缩包"),
    _admin: str = Depends(verify_admin),
) -> Dict[str, Any]:
    """解析并校验上传的 ZIP 包，提取 manifest.json 和 server.py 信息供前端确认预览"""
    if not file.filename or not file.filename.lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="上传文件必须为 .zip 格式")

    content = await file.read()
    try:
        result = plugin_manager.inspect_plugin_zip(content)
        return result
    except PluginValidationError as pve:
        raise HTTPException(status_code=400, detail=str(pve))
    except Exception as exc:
        logger.exception("Unexpected error during plugin inspection: %s", exc)
        raise HTTPException(status_code=500, detail=f"解压预检失败: {exc}")


@api_router.post(
    "/plugins/publish",
    response_model=RegisteredService,
    summary="一键发布并上线 MCP 插件",
)
async def publish_plugin(
    request: Request,
    file: UploadFile = File(..., description="MCP 插件 ZIP 压缩包"),
    service_id: Optional[str] = Form(None, description="自定义覆盖 service_id"),
    name: Optional[str] = Form(None, description="自定义覆盖服务显示名称"),
    description: Optional[str] = Form(None, description="自定义覆盖服务描述"),
    owner: Optional[str] = Form(None, description="维护团队/负责人"),
    category: Optional[str] = Form("自研业务", description="业务分类"),
    env_config: Optional[str] = Form(None, description="首次启动前保存的服务级环境变量 JSON"),
    _admin: str = Depends(verify_admin),
) -> RegisteredService:
    """一键解压、启动微服务、发现工具、持久化并动态挂载至 MCP Gateway"""
    if not file.filename or not file.filename.lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="上传文件必须为 .zip 格式")

    content = await file.read()
    try:
        inspect_info = plugin_manager.inspect_plugin_zip(content)
    except PluginValidationError as pve:
        raise HTTPException(status_code=400, detail=str(pve))

    if inspect_info.get("missing_dependencies"):
        missing = ", ".join(inspect_info["missing_dependencies"])
        pack_cmd = inspect_info.get("recommended_pack_cmd") or "python3 pack.py"
        raise HTTPException(status_code=400, detail=f"插件缺少运行依赖: {missing}。请执行: {pack_cmd}")

    target_service_id = service_id.strip() if service_id else inspect_info["service_id"]
    service_name = name.strip() if name else inspect_info["name"]
    service_desc = description.strip() if description else inspect_info["description"]
    service_owner = owner.strip() if owner else inspect_info["author"]
    manifest = inspect_info["manifest"]

    store = get_store(request)
    aggregator = get_aggregator(request)

    try:
        plugin_manager.service_directory(target_service_id)
        initial = ServiceEnvUpdateRequest.model_validate_json(env_config) if env_config else ServiceEnvUpdateRequest()
    except PluginValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except ValidationError as exc:
        raise _env_request_error(exc) from None

    async with plugin_manager.service_lock(target_service_id):
        existing = await store.get_service(target_service_id)
        if existing and existing.runtime_mode != "managed_process":
            raise HTTPException(status_code=409, detail="插件服务 ID 与已注册的远程服务冲突")
        try:
            manifest_examples = (
                [str(x) for x in manifest["usage_examples"] if isinstance(x, str) and x.strip()]
                if isinstance(manifest.get("usage_examples"), list)
                else []
            )
            reg = ServiceRegistration(
                service_id=target_service_id, name=service_name, description=service_desc,
                endpoint_url=existing.endpoint_url if existing else "http://127.0.0.1:1/mcp",
                version=str(manifest.get("version") or "1.0.0").strip() or "1.0.0",
                owner=service_owner, category=category or "自研业务",
                credential_schema=manifest.get("credential_schema"), trusted_credential_recipient=False,
                runtime_mode="managed_process", env_schema=inspect_info["env_schema"],
                usage_examples=manifest_examples,
                admin_extension=(
                    str(manifest["admin_extension"]).strip()
                    if isinstance(manifest.get("admin_extension"), str) and manifest["admin_extension"].strip()
                    else None
                ),
            )
            fields = {field.key: field for field in reg.env_schema}
            keys = [item.key for item in initial.items] + initial.delete_keys
            if len(keys) != len(set(keys)) or not set(keys) <= fields.keys():
                raise ValueError("环境变量更新包含未知、重复或相互冲突的字段")
            for item in initial.items:
                fields[item.key].validate_value(item.value.get_secret_value())
            if any(fields[item.key].secret for item in initial.items):
                get_fernet()
            supplied = {item.key for item in initial.items}
            if not existing and any(field.required and not field.default and field.key not in supplied for field in reg.env_schema):
                raise ValueError("请填写首次启动所需的环境变量")
            if existing:
                await asyncio.to_thread(plugin_manager.stop_service, target_service_id)
            plugin_manager.extract_plugin(content, target_service_id)
            svc = await store.register_service(reg)
            if keys:
                await store.save_service_env_config(target_service_id, initial, _admin)
                svc = await store.get_service(target_service_id) or svc
        except (ValueError, RuntimeError, InvalidToken) as exc:
            raise _env_request_error(exc) from None
        except PluginValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        except OSError:
            raise HTTPException(status_code=503, detail="无法写入插件目录") from None

        restarted = await restart_managed_service(store, aggregator, svc)
        if not restarted.success:
            raise HTTPException(status_code=502, detail=restarted.message)
        return await store.get_service(target_service_id) or svc


# --- 服务管理路由 ---


@api_router.post(
    "/services/register",
    response_model=RegisteredService,
    summary="注册新 MCP 服务",
)
async def register_service(
    registration: ServiceRegistration,
    request: Request,
    _admin: str = Depends(verify_admin),
) -> RegisteredService:
    """注册新服务：执行连接探测、工具发现、基线快照入库与网关动态挂载"""
    validate_endpoint_url(registration.endpoint_url)
    if registration.runtime_mode != "remote":
        raise HTTPException(status_code=422, detail="托管服务须通过 ZIP 插件发布")
    # 凭据接收方默认不受信任，禁止通过注册载荷自声明可信
    registration.trusted_credential_recipient = False
    store = get_store(request)
    aggregator = get_aggregator(request)

    # 1. 持久化服务记录
    try:
        svc = await store.register_service(registration)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None

    # 2. 发现成功后再安全提交快照（即使首次未能连上也不导致崩溃或清空）
    try:
        tools = await discover_tools(registration.endpoint_url, registration.service_id)
        if tools:
            await store.save_tools(registration.service_id, tools, preserve_policies=True)
            logger.info("Discovered %d tools for service %s", len(tools), registration.service_id)
    except Exception as exc:
        logger.warning("Initial tool discovery for %s was not ready: %s", registration.service_id, exc)

    # 3. 动态挂载至 MCP 聚合网关
    try:
        aggregator.mount_service(registration.service_id, registration.endpoint_url)
    except Exception as exc:
        logger.error("Failed to dynamically mount service %s: %s", registration.service_id, exc)

    return svc


@api_router.get(
    "/services",
    response_model=List[RegisteredService],
    summary="列出已注册服务",
)
@api_router.get(
    "/servers",
    response_model=List[RegisteredService],
    summary="列出已注册服务 (alias)",
)
async def list_services(
    request: Request,
    status: Optional[ServiceStatus] = None,
    _admin: str = Depends(verify_admin),
) -> List[RegisteredService]:
    """列出所有已注册服务，支持状态过滤"""
    store = get_store(request)
    services = await store.list_services(status=status)
    return [_attach_admin_extension(s) for s in services]


@api_router.get(
    "/services/{service_id}",
    response_model=RegisteredService,
    summary="查询服务详情",
)
@api_router.get(
    "/servers/{service_id}",
    response_model=RegisteredService,
    summary="查询服务详情 (alias)",
)
async def get_service(
    service_id: str,
    request: Request,
    _admin: str = Depends(verify_admin),
) -> RegisteredService:
    """查询指定服务详细信息"""
    store = get_store(request)
    svc = await store.get_service(service_id)
    if not svc:
        raise HTTPException(status_code=404, detail=f"Service '{service_id}' not found")
    return _attach_admin_extension(svc)


@api_router.post(
    "/services/{service_id}/test",
    summary="测试服务连接",
)
@api_router.post(
    "/servers/{service_id}/test",
    summary="测试服务连接 (alias)",
)
async def test_service_connection(
    service_id: str,
    request: Request,
    _admin: str = Depends(verify_admin),
) -> Dict[str, Any]:
    """测试指定服务的连接与可用性"""
    store = get_store(request)
    svc = await store.get_service(service_id)
    if not svc:
        raise HTTPException(status_code=404, detail=f"Service '{service_id}' not found")

    start_time = time.time()
    try:
        async with Client(svc.endpoint_url) as client:
            tools = await client.list_tools()
            duration_ms = round((time.time() - start_time) * 1000, 2)
            await store.update_downstream_status(service_id, "available", None)
            return {
                "success": True,
                "service_id": service_id,
                "endpoint_url": svc.endpoint_url,
                "latency_ms": duration_ms,
                "tools_count": len(tools),
                "message": f"连接正常，探测到 {len(tools)} 个能力工具 (耗时 {duration_ms}ms)",
            }
    except Exception as exc:
        duration_ms = round((time.time() - start_time) * 1000, 2)
        logger.warning("Connection test failed for %s (%s): %s", service_id, svc.endpoint_url, exc)
        await store.update_downstream_status(service_id, "unavailable", str(exc))
        return {
            "success": False,
            "service_id": service_id,
            "endpoint_url": svc.endpoint_url,
            "latency_ms": duration_ms,
            "error": str(exc),
            "message": f"连接失败: {exc}",
        }


@api_router.post(
    "/services/{service_id}/refresh",
    summary="刷新工具定义",
)
async def refresh_service_tools(
    service_id: str,
    request: Request,
    _admin: str = Depends(verify_admin),
) -> Dict[str, Any]:
    """重新连接远程 MCP Server 并刷新工具定义列表（串行化保护与安全快照比对）"""
    store = get_store(request)
    aggregator = get_aggregator(request)

    svc = await store.get_service(service_id)
    if not svc:
        raise HTTPException(status_code=404, detail=f"Service '{service_id}' not found")

    # 同一服务刷新串行化
    lock = await _get_service_lock(service_id)
    async with lock:
        try:
            tools = await discover_tools(svc.endpoint_url, service_id)
        except Exception as exc:
            logger.warning("Refresh tool discovery failed for %s: %s", service_id, exc)
            raise HTTPException(
                status_code=502,
                detail=f"Failed to refresh tools from upstream '{svc.endpoint_url}': {exc}. Existing tools and policies have been preserved.",
            )

        # 若存在落地 manifest.json，先合并其显式声明；未显式声明的工具凭据要求由 preserve_policies=True 兜底保留
        local_manifest = _load_service_manifest(service_id)
        if local_manifest:
            _apply_manifest_tool_overrides(tools, local_manifest)

        # 发现成功后再安全提交快照，保留此前管理员调整过的人工策略与已有凭据声明
        await store.save_tools(service_id, tools, preserve_policies=True)

        # 重新挂载服务代理
        try:
            aggregator.mount_service(service_id, svc.endpoint_url)
        except Exception as exc:
            logger.warning("Refresh remount for %s: %s", service_id, exc)

        return {
            "service_id": service_id,
            "tools_discovered": len(tools),
            "status": "refreshed",
        }


@api_router.get(
    "/services/{service_id}/env-config", response_model=ServiceEnvConfigResponse,
    response_model_exclude_none=True, summary="读取托管服务的环境变量配置",
)
async def get_service_env_config(
    service_id: str, request: Request, _admin: str = Depends(verify_admin)
) -> ServiceEnvConfigResponse:
    try:
        return await get_store(request).get_service_env_config(service_id)
    except (KeyError, ValueError) as exc:
        raise _env_request_error(exc) from None


@api_router.put(
    "/services/{service_id}/env-config", response_model=ServiceEnvConfigResponse,
    response_model_exclude_none=True, summary="保存托管服务的环境变量配置",
)
async def update_service_env_config(
    service_id: str, request: Request, _admin: str = Depends(verify_admin)
) -> ServiceEnvConfigResponse:
    # FastAPI 的默认请求验证错误可能带回 input。此接口统一返回无输入值的错误。
    try:
        payload = ServiceEnvUpdateRequest.model_validate_json(await request.body())
    except ValidationError as exc:
        raise _env_request_error(exc) from None
    store = get_store(request)
    async with plugin_manager.service_lock(service_id):
        try:
            config = await store.save_service_env_config(service_id, payload, _admin)
        except (KeyError, ValueError, RuntimeError, InvalidToken) as exc:
            raise _env_request_error(exc) from None
        if payload.restart_after_save:
            service = await store.get_service(service_id)
            if service is None:
                raise HTTPException(status_code=404, detail="服务不存在")
            if service.status == ServiceStatus.INACTIVE:
                config.restart = ServiceRestartResponse(
                    service_id=service.id, success=False, status=service.status, endpoint_url=service.endpoint_url,
                    applied_env_config_version=service.applied_env_config_version, needs_restart=service.needs_restart,
                    message="配置已保存。请先启用已停用的服务",
                )
            else:
                restarted = await restart_managed_service(store, get_aggregator(request), service)
                config = await store.get_service_env_config(service_id)
                config.restart = restarted
        return config


@api_router.post(
    "/services/{service_id}/restart", response_model=ServiceRestartResponse,
    summary="重启托管服务并应用最新环境变量",
)
async def restart_service(
    service_id: str, request: Request, _admin: str = Depends(verify_admin)
) -> ServiceRestartResponse:
    store = get_store(request)
    async with plugin_manager.service_lock(service_id):
        service = await store.get_service(service_id)
        if service is None:
            raise HTTPException(status_code=404, detail="服务不存在")
        if service.runtime_mode != "managed_process" or service.status == ServiceStatus.INACTIVE:
            raise HTTPException(status_code=409, detail="仅可重启已启用的托管服务")
        return await restart_managed_service(store, get_aggregator(request), service)


@api_router.put(
    "/services/{service_id}/status",
    response_model=RegisteredService,
    summary="更新服务状态",
)
async def update_service_status(
    service_id: str,
    payload: UpdateServiceStatusRequest,
    request: Request,
    _admin: str = Depends(verify_admin),
) -> RegisteredService:
    """更新服务状态（启用/停用/降级）"""
    store = get_store(request)
    async with plugin_manager.service_lock(service_id):
        service = await store.get_service(service_id)
        if not service:
            raise HTTPException(status_code=404, detail=f"Service '{service_id}' not found")
        if service.runtime_mode == "managed_process":
            aggregator = get_aggregator(request)
            if payload.status == ServiceStatus.ACTIVE and not plugin_manager.is_service_running(service_id):
                restarted = await restart_managed_service(store, aggregator, service)
                if not restarted.success:
                    raise HTTPException(status_code=502, detail=restarted.message)
                return await store.get_service(service_id) or service
            if payload.status == ServiceStatus.INACTIVE:
                await asyncio.to_thread(plugin_manager.stop_service, service_id)
                await aggregator.unmount_service(service_id)
        return await store.update_service_status(service_id, payload.status) or service


@api_router.put(
    "/services/{service_id}/credential-trust",
    response_model=RegisteredService,
    summary="管理员独立确认或撤销个人凭据接收方信任状态",
)
@api_router.post(
    "/services/{service_id}/credential-trust",
    response_model=RegisteredService,
    summary="管理员独立确认或撤销个人凭据接收方信任状态 (POST alias)",
)
@api_router.put(
    "/servers/{service_id}/credential-trust",
    response_model=RegisteredService,
    summary="管理员独立确认或撤销个人凭据接收方信任状态 (alias)",
)
async def update_service_credential_trust(
    service_id: str,
    payload: CredentialTrustUpdate,
    request: Request,
    _admin: str = Depends(verify_admin),
) -> RegisteredService:
    """由管理员独立确认某服务是否可接收个人凭据，并绑定其当前版本与目标地址"""
    store = get_store(request)
    svc = await store.get_service(service_id)
    if not svc:
        raise HTTPException(status_code=404, detail=f"Service '{service_id}' not found")

    if payload.trusted:
        env = os.getenv("HUB_ENV", "development").strip().lower()
        transport_eval = evaluate_credential_transport(
            svc.endpoint_url,
            getattr(svc, "runtime_mode", "") or "",
        )
        if not transport_eval.protected:
            if env == "production" and is_https_required_for_credentials():
                raise HTTPException(
                    status_code=400,
                    detail="生产环境已开启 HUB_REQUIRE_HTTPS_FOR_CREDENTIALS=true：仅允许对 https:// 或托管本地回环端点的服务确认个人凭据接收方信任。",
                )
            logger.warning(
                "Confirming credential trust for non-HTTPS endpoint: service_id=%s endpoint_url=%s (%s)",
                service_id,
                svc.endpoint_url,
                transport_eval.warning,
            )

    updated = await store.confirm_credential_trust(service_id, payload.trusted, confirmed_by=_admin)
    if not updated:
        raise HTTPException(status_code=404, detail=f"Service '{service_id}' not found")
    return updated


@api_router.patch(
    "/services/{service_id}",
    response_model=RegisteredService,
    summary="更新服务元数据",
)
@api_router.patch(
    "/servers/{service_id}",
    response_model=RegisteredService,
    summary="更新服务元数据 (alias)",
)
async def update_service_metadata(
    service_id: str,
    payload: ServiceMetadataUpdate,
    request: Request,
    _admin: str = Depends(verify_admin),
) -> RegisteredService:
    """更新服务显示名称、业务描述、维护人元数据"""
    store = get_store(request)
    svc = await store.update_service_metadata(
        service_id=service_id,
        name=payload.name,
        description=payload.description,
        owner=payload.owner,
        category=payload.category,
        auth_mode=payload.auth_mode,
        auth_label=payload.auth_label,
        auth_guide=payload.auth_guide,
        auth_entry_url=payload.auth_entry_url,
        usage_examples=payload.usage_examples,
    )
    if not svc:
        raise HTTPException(status_code=404, detail=f"Service '{service_id}' not found")
    return _attach_admin_extension(svc)



@api_router.get(
    "/tools",
    response_model=List[RegisteredTool],
    summary="列出所有工具",
)
async def list_tools(
    request: Request,
    service_id: Optional[str] = None,
    _admin: str = Depends(verify_admin),
) -> List[RegisteredTool]:
    """列出所有已注册工具，支持按服务 ID 过滤"""
    store = get_store(request)
    return await store.list_tools(service_id=service_id)


_CALLER_SOURCE_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


class ToolTestRequest(BaseModel):
    """工具在线测试入参"""
    arguments: Dict[str, Any] = {}
    simulate_emp_no: Optional[str] = None
    caller_source: Optional[str] = None
    eval_meta: Optional[Dict[str, Any]] = None


@api_router.get(
    "/tools/{tool_id}",
    response_model=RegisteredTool,
    summary="查询工具详情",
)
async def get_tool_detail(
    tool_id: str,
    request: Request,
    _admin: str = Depends(verify_admin),
) -> RegisteredTool:
    """根据 ID 或命名空间名称查询工具详情"""
    store = get_store(request)
    if "__" in tool_id:
        tool = await store.get_tool_by_namespace_name(tool_id)
        if tool:
            return tool
    all_tools = await store.list_tools()
    for t in all_tools:
        if t.id == tool_id or t.name == tool_id or f"{t.service_id}__{t.name}" == tool_id:
            return t
    raise HTTPException(status_code=404, detail=f"Tool '{tool_id}' not found")


@api_router.patch(
    "/tools/{tool_id}/policy",
    response_model=RegisteredTool,
    summary="修改工具治理策略",
)
async def update_tool_policy(
    tool_id: str,
    payload: ToolPolicyUpdate,
    request: Request,
    _admin: str = Depends(verify_admin),
) -> RegisteredTool:
    """修改工具风险等级（L0-L3）与人工确认规则"""
    store = get_store(request)
    tool = await store.update_tool_policy(
        tool_id=tool_id,
        risk_level=payload.risk_level,
        requires_confirmation=payload.requires_confirmation,
    )
    if not tool:
        raise HTTPException(status_code=404, detail=f"Tool '{tool_id}' not found")
    return tool


@api_router.post(
    "/tools/{tool_id}/test",
    summary="在线受控测试工具调用",
)
async def test_tool_call(
    tool_id: str,
    payload: ToolTestRequest,
    request: Request,
    _admin: str = Depends(verify_admin),
) -> Dict[str, Any]:
    """通过 Hub 调用下游 MCP Server 执行工具受控测试"""
    store = get_store(request)
    start_time = time.time()
    user_id = _admin
    raw_source = (payload.caller_source or "").strip()
    source_tag = raw_source if _CALLER_SOURCE_RE.fullmatch(raw_source) else "admin-debugger"
    sim_emp = (payload.simulate_emp_no or "").strip()
    effective_user_id = sim_emp if sim_emp else (str(user_id).strip() if user_id else "")
    client_id = f"{source_tag}(as:{sim_emp})" if sim_emp else source_tag
    clean_params = dict(desensitize_params(payload.arguments))
    if sim_emp:
        clean_params["_simulate_emp_no"] = sim_emp
    if isinstance(payload.eval_meta, dict) and payload.eval_meta:
        meta_json = json.dumps(payload.eval_meta, ensure_ascii=False, default=str)
        if len(meta_json) <= 500:
            clean_params["_eval_meta"] = payload.eval_meta
        else:
            clean_params["_eval_meta"] = {"_truncated": meta_json[:500]}

    # 1. 精确查找工具
    tool = None
    if "__" in tool_id:
        tool = await store.get_tool_by_namespace_name(tool_id)
    if not tool:
        all_tools = await store.list_tools()
        for t in all_tools:
            if (
                t.id == tool_id
                or t.namespace_name == tool_id
                or f"{t.service_id}__{t.name}" == tool_id
                or f"{t.service_id}_{t.name}" == tool_id
                or t.name == tool_id
            ):
                tool = t
                break

    if not tool:
        duration_ms = round((time.time() - start_time) * 1000, 2)
        await store.save_invocation_log({
            "user_id": user_id,
            "client_id": client_id,
            "tool_name": tool_id,
            "service_id": "unknown",
            "params_summary": clean_params,
            "result_status": f"rejected: tool '{tool_id}' not found",
            "duration_ms": duration_ms,
            "client_ip": get_current_client_ip(),
            "risk_level": "",
            "response_bytes": 0,
        })
        raise HTTPException(status_code=404, detail=f"Tool '{tool_id}' not found")

    tool_risk_level = str(getattr(getattr(tool, "risk_level", ""), "value", getattr(tool, "risk_level", "")) or "").strip().upper()

    # 2. 检查所属服务状态
    svc = await store.get_service(tool.service_id)
    if not svc:
        duration_ms = round((time.time() - start_time) * 1000, 2)
        await store.save_invocation_log({
            "user_id": user_id,
            "client_id": client_id,
            "tool_name": tool.id,
            "service_id": tool.service_id,
            "params_summary": clean_params,
            "result_status": f"rejected: service '{tool.service_id}' not found",
            "duration_ms": duration_ms,
            "client_ip": get_current_client_ip(),
            "risk_level": tool_risk_level,
            "response_bytes": 0,
        })
        raise HTTPException(status_code=404, detail=f"Service '{tool.service_id}' not found")

    if svc.status != ServiceStatus.ACTIVE:
        duration_ms = round((time.time() - start_time) * 1000, 2)
        await store.save_invocation_log({
            "user_id": user_id,
            "client_id": client_id,
            "tool_name": tool.id,
            "service_id": tool.service_id,
            "params_summary": clean_params,
            "result_status": f"rejected: service '{tool.service_id}' is {svc.status.value}",
            "duration_ms": duration_ms,
            "client_ip": get_current_client_ip(),
            "risk_level": tool_risk_level,
            "response_bytes": 0,
        })
        raise HTTPException(
            status_code=403,
            detail=f"Service '{tool.service_id}' is currently {svc.status.value}. Debug test call is blocked.",
        )

    # 3. 执行测试调用下游
    downstream_headers: Dict[str, str] = {}
    user_ctx: Optional[Dict[str, Any]] = None
    downstream_user_id = effective_user_id
    if downstream_user_id and downstream_user_id.lower() != "guest":
        downstream_headers["X-Hub-User-Id"] = downstream_user_id
        if _is_trusted_internal_endpoint(
            svc.endpoint_url, svc.id, honor_user_question_allowlist=False
        ):
            user_ctx = await resolve_user_context(downstream_user_id)
            if user_ctx is not None:
                if user_ctx.get("is_active") is False:
                    duration_ms = round((time.time() - start_time) * 1000, 2)
                    await store.save_invocation_log({
                        "user_id": user_id,
                        "client_id": client_id,
                        "tool_name": tool.id,
                        "service_id": tool.service_id,
                        "params_summary": clean_params,
                        "result_status": f"rejected: user '{downstream_user_id}' is inactive in RgOne",
                        "duration_ms": duration_ms,
                        "client_ip": get_current_client_ip(),
                        "risk_level": tool_risk_level,
                        "response_bytes": 0,
                    })
                    raise HTTPException(
                        status_code=403,
                        detail=f"User '{downstream_user_id}' is inactive or disabled. Debug test call is blocked.",
                    )
                downstream_headers["X-Hub-User-Context"] = encode_user_context_header(user_ctx)

    try:
        if downstream_headers:
            client = Client(StreamableHttpTransport(
                svc.endpoint_url, headers=downstream_headers
            ))
        else:
            client = Client(svc.endpoint_url)
        async with client:
            res = await client.call_tool(tool.name, payload.arguments)
            duration_ms = round((time.time() - start_time) * 1000, 2)
            content_list = []
            if hasattr(res, "content"):
                for c in res.content:
                    if hasattr(c, "text"):
                        content_list.append(c.text)
                    elif hasattr(c, "model_dump"):
                        content_list.append(c.model_dump())
                    else:
                        content_list.append(str(c))
            elif hasattr(res, "model_dump"):
                content_list = res.model_dump()
            else:
                content_list = str(res)

            response_bytes = len(
                json.dumps(content_list, ensure_ascii=False, default=str).encode("utf-8")
            )
            is_error = bool(getattr(res, "isError", False))
            status_str = "tool_error" if is_error else "success"
            await store.save_invocation_log({
                "user_id": user_id,
                "client_id": client_id,
                "tool_name": tool.id,
                "service_id": tool.service_id,
                "params_summary": clean_params,
                "result_status": status_str,
                "duration_ms": duration_ms,
                "client_ip": get_current_client_ip(),
                "risk_level": tool_risk_level,
                "response_bytes": response_bytes,
            })
            resp_body: Dict[str, Any] = {
                "tool_name": tool.name,
                "service_id": tool.service_id,
                "status": status_str,
                "is_error": is_error,  # 供 L2 多模型 Evals Runner 统计工具成功率
                "duration_ms": duration_ms,  # 工具侧执行耗时（毫秒）
                "result": content_list,
            }
            if sim_emp:
                resp_body["simulated_user_context"] = user_ctx
            return resp_body
    except Exception as exc:
        duration_ms = round((time.time() - start_time) * 1000, 2)
        logger.warning("Tool test execution error for %s: %s", tool_id, exc)
        await store.save_invocation_log({
            "user_id": user_id,
            "client_id": client_id,
            "tool_name": tool.id,
            "service_id": tool.service_id,
            "params_summary": clean_params,
            "result_status": f"exception: {exc}",
            "duration_ms": duration_ms,
            "client_ip": get_current_client_ip(),
            "risk_level": tool_risk_level,
            "response_bytes": len(str(exc).encode("utf-8")),
        })
        exc_body: Dict[str, Any] = {
            "tool_name": tool.name,
            "service_id": tool.service_id,
            "status": "exception",
            "is_error": True,
            "duration_ms": duration_ms,
            "error": str(exc),
        }
        if sim_emp:
            exc_body["simulated_user_context"] = user_ctx
        return exc_body


# --- 仪表盘、系统与审计接口 ---


@api_router.get(
    "/dashboard/summary",
    summary="首页统计概览",
)
async def get_dashboard_summary(
    request: Request,
    _admin: str = Depends(verify_audit_or_admin),
) -> Dict[str, Any]:
    """获取管理端首页运行总览指标（与门户概览共享真实调用统计）"""
    store = get_store(request)
    services = await store.list_services()
    tools = await store.list_tools()
    inv_summary = await store.get_invocation_summary()
    portal_ov = await store.get_portal_overview()

    active = sum(1 for s in services if s.status == ServiceStatus.ACTIVE)
    inactive = sum(1 for s in services if s.status == ServiceStatus.INACTIVE)
    degraded = sum(1 for s in services if s.status == ServiceStatus.DEGRADED)

    return {
        "servers_total": len(services),
        "servers_active": active,
        "servers_inactive": inactive,
        "servers_degraded": degraded,
        "tools_total": len(tools),
        "calls_total": inv_summary["calls_total"],
        "calls_success": inv_summary["calls_success"],
        "calls_failed": inv_summary["calls_failed"],
        "health_rate": portal_ov.health_rate,
        "daily_trends": [t.model_dump() for t in portal_ov.daily_trends],
    }


class UserRevocationRequest(BaseModel):
    """员工凭证吊销/恢复请求"""
    reason: str = ""
    revoked_before: Optional[int] = None


@api_router.post(
    "/internal/users/{emp_no}/revoke",
    summary="内部接口：停用员工并吊销此前签发的所有 JWT/MCP Token",
)
async def internal_revoke_user(
    emp_no: str,
    request: Request,
    body: Optional[UserRevocationRequest] = None,
    _: None = Depends(verify_internal_secret),
) -> Dict[str, Any]:
    """停用员工时调用：立即封禁其 Web JWT 与所有历史 ide-client 长效 MCP Token"""
    store = get_store(request)
    now_ts = int(time.time())
    cutoff = body.revoked_before if (body and body.revoked_before is not None) else now_ts
    reason = body.reason if body else "employee_disabled"
    result = await store.set_user_revocation(
        emp_no=emp_no.strip(),
        is_active=False,
        revoked_before=cutoff,
        reason=reason,
    )
    invalidate_user_context(emp_no.strip())
    return result


@api_router.post(
    "/internal/users/{emp_no}/restore",
    summary="内部接口：复职恢复员工访问状态（历史旧 Token 仍维持吊销）",
)
async def internal_restore_user(
    emp_no: str,
    request: Request,
    body: Optional[UserRevocationRequest] = None,
    _: None = Depends(verify_internal_secret),
) -> Dict[str, Any]:
    """员工复职时调用：恢复账号可用，但保留原有 revoked_before 水位线以防止停用前旧 Token 复活"""
    store = get_store(request)
    reason = body.reason if body else "employee_restored"
    result = await store.set_user_revocation(
        emp_no=emp_no.strip(),
        is_active=True,
        revoked_before=None,
        reason=reason,
    )
    invalidate_user_context(emp_no.strip())
    return result


@api_router.post(
    "/internal/users/{emp_no}/ide-token",
    summary="内部接口：为在职员工签发 ide-client 长效 MCP Token",
)
async def internal_issue_ide_token(
    emp_no: str,
    request: Request,
    _: None = Depends(verify_internal_secret),
) -> Dict[str, str]:
    """仅供 RgOne 后端通过 X-Internal-Secret 换取员工 ide-client 长效 MCP Token"""
    from src.governance.auth import create_access_token

    clean_emp_no = emp_no.strip()
    if not clean_emp_no or clean_emp_no.lower() == "guest":
        raise HTTPException(status_code=400, detail="无效的员工工号")

    store = get_store(request)
    rec = await store.get_user_revocation(clean_emp_no)
    if rec and not rec["is_active"]:
        raise HTTPException(status_code=403, detail="员工账号已停用，禁止签发 MCP Token")

    token = create_access_token(user_id=clean_emp_no, client_id="ide-client")
    config = getattr(request.app.state, "config", None)
    configured_url = getattr(config, "public_mcp_url", None) if config else None
    if configured_url and str(configured_url).strip():
        gateway_url = str(configured_url).strip()
    else:
        gateway_url = f"{str(request.base_url).rstrip('/')}/mcp"

    return {
        "user_id": clean_emp_no,
        "token": token,
        "gateway_url": gateway_url,
    }


@api_router.get(
    "/system/status",
    summary="系统运行状态",
)
async def get_system_status(
    request: Request,
    _admin: str = Depends(verify_admin),
) -> Dict[str, Any]:
    """获取 Hub Core 运行状态与基础配置"""
    config = getattr(request.app.state, "config", None)
    store = get_store(request)
    services = await store.list_services()

    return {
        "hub_name": getattr(config, "hub_name", "AI Capability Hub") if config else "AI Capability Hub",
        "hub_version": getattr(config, "hub_version", "0.2.2") if config else "0.2.2",
        "status": "ready",
        "database": getattr(config, "database_url", "sqlite:///data/hub.db") if config else "sqlite:///data/hub.db",
        "mcp_endpoint": getattr(config, "mcp_endpoint_path", "/mcp") if config else "/mcp",
        "upstream_services_count": len(services),
    }


@api_router.get(
    "/audit-logs",
    summary="调用审计日志",
)
@api_router.get(
    "/logs",
    summary="调用审计日志（别名）",
)
async def list_audit_logs(
    request: Request,
    service_id: Optional[str] = None,
    tool_name: Optional[str] = None,
    status: Optional[str] = None,
    user_id: Optional[str] = None,
    question_keyword: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    _admin: str = Depends(verify_audit_or_admin),
) -> Dict[str, Any]:
    """查询工具调用审计日志（支持分页、多维过滤、单/多工号筛选与用户原始提问模糊检索）"""
    store = get_store(request)
    items, total = await store.list_invocation_logs(
        service_id=service_id,
        tool_name=tool_name,
        status=status,
        user_id=user_id,
        question_keyword=question_keyword,
        limit=limit,
        offset=offset,
    )
    return {
        "items": items,
        "total": total,
    }


@api_router.get(
    "/audit-logs/traces",
    summary="调用审计按提问聚合（Trace 视图）",
)
async def list_audit_log_traces(
    request: Request,
    service_id: Optional[str] = None,
    tool_name: Optional[str] = None,
    status: Optional[str] = None,
    user_id: Optional[str] = None,
    question_keyword: Optional[str] = None,
    gap_seconds: int = Query(600, ge=30, le=3600),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    _admin: str = Depends(verify_audit_or_admin),
) -> Dict[str, Any]:
    """按 (user_id, normalized_user_question) 与时间间隔归并多步调用 Trace，保证筛选不切碎同会话步骤"""
    store = get_store(request)
    items, total, scan_truncated = await store.list_invocation_traces(
        service_id=service_id,
        tool_name=tool_name,
        status=status,
        user_id=user_id,
        question_keyword=question_keyword,
        gap_seconds=gap_seconds,
        limit=limit,
        offset=offset,
    )
    return {
        "items": items,
        "total": total,
        "scan_truncated": scan_truncated,
        "gap_seconds": gap_seconds,
    }


@api_router.get(
    "/stats/usage",
    summary="按服务与工具聚合的调用统计",
)
async def get_usage_stats(
    request: Request,
    days: int = Query(30, ge=0, le=3650),
    _admin: str = Depends(verify_audit_or_admin),
) -> Dict[str, Any]:
    """按 service_id 与 service_id:tool_name 聚合近 N 天调用次数、失败次数、成功率与平均耗时"""
    store = get_store(request)
    return await store.get_usage_stats(days=days)


@api_router.get(
    "/stats/analytics",
    summary="MCP 工具全景看板聚合统计",
)
async def get_stats_analytics(
    request: Request,
    range: Literal["today", "7d", "30d"] = Query("7d", description="统计区间: today / 7d / 30d"),
    limit: int = Query(20, ge=1, le=200, description="Top 工具与 Top 员工返回上限"),
    _admin: str = Depends(verify_audit_or_admin),
) -> Dict[str, Any]:
    """按北京时间聚合全局调用汇总、连续日趋势、Top 工具（含 Top 5 用户）、Top 员工及异常分布"""
    store = get_store(request)
    return await store.get_analytics(range_key=range, limit=limit)


@api_router.get(
    "/stats/users/{user_id}/summary",
    summary="单员工 MCP 全景聚合统计",
)
async def get_user_stats_summary(
    user_id: str,
    request: Request,
    range: Literal["7d", "30d", "90d"] = Query("30d", description="统计区间: 7d / 30d / 90d"),
    _admin: str = Depends(verify_audit_or_admin),
) -> Dict[str, Any]:
    """按北京时间聚合指定员工的调用汇总、高风险调用次数、连续日趋势、常用工具 Top 10 与最近异常"""
    store = get_store(request)
    return await store.get_user_analytics_summary(user_id=user_id, range_key=range)


@api_router.get(
    "/stats/tools/{service_id}/{tool_name}/summary",
    summary="单工具 MCP 全景聚合统计",
)
async def get_tool_stats_summary(
    service_id: str,
    tool_name: str,
    request: Request,
    range: Literal["7d", "30d", "90d"] = Query("30d", description="统计区间: 7d / 30d / 90d"),
    _admin: str = Depends(verify_audit_or_admin),
) -> Dict[str, Any]:
    """按北京时间聚合指定工具的调用汇总、响应体大小、连续日趋势、Top 10 用户、异常分布与最近调用"""
    store = get_store(request)
    return await store.get_tool_analytics_summary(
        service_id=service_id,
        tool_name=tool_name,
        range_key=range,
    )


@api_router.get(
    "/stats/users-usage",
    summary="全量员工 MCP 用量聚合（不截断）",
)
async def get_all_users_usage_stats(
    request: Request,
    range: Literal["today", "7d", "30d", "90d"] = Query("30d", description="统计区间: today / 7d / 30d / 90d"),
    _admin: str = Depends(verify_audit_or_admin),
) -> Dict[str, Any]:
    """按北京时间聚合时间窗内全部有调用记录的员工用量，供部门汇总使用"""
    store = get_store(request)
    return await store.get_all_users_usage(range_key=range)


@api_router.get(
    "/admin/permission-requests",
    response_model=List[PermissionRequest],
    summary="管理端：查询所有功能权限申请单",
)
async def list_admin_permission_requests(
    request: Request,
    user_id: Optional[str] = None,
    status: Optional[PermissionRequestStatus] = None,
    limit: Optional[int] = Query(None, ge=1, le=500),
    offset: int = Query(0, ge=0),
    _admin: str = Depends(verify_admin),
) -> List[PermissionRequest]:
    """管理端查询权限申请单列表（支持可选分页）"""
    store = get_store(request)
    return await store.list_permission_requests(
        user_id=user_id,
        status=status,
        limit=limit,
        offset=offset,
    )


def _extract_trusted_client_ip(request: Request) -> str:
    """仅当直连来源命中 TRUSTED_PROXY_IPS 时采信反代转发头，防止伪造 X-Forwarded-For。"""
    peer_host = (request.client.host if request.client and request.client.host else "").strip()
    if not peer_host:
        return ""
    raw_trusted = os.getenv("TRUSTED_PROXY_IPS", "127.0.0.1,::1,172.16.0.0/12")
    nets = []
    for item in raw_trusted.split(","):
        s = item.strip()
        if not s:
            continue
        try:
            nets.append(ipaddress.ip_network(s, strict=False))
        except ValueError:
            continue

    def _is_trusted(ip_str: str) -> bool:
        if not ip_str or ip_str.lower() == "testclient":
            return False
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError:
            return False
        return any(ip_obj in net for net in nets)

    if not _is_trusted(peer_host):
        return peer_host

    real_ip = (request.headers.get("X-Real-IP") or "").strip()
    if real_ip:
        try:
            ipaddress.ip_address(real_ip)
            return real_ip
        except ValueError:
            pass

    forwarded = (request.headers.get("X-Forwarded-For") or "").strip()
    if forwarded:
        parts = [p.strip() for p in forwarded.split(",") if p.strip()]
        for part in reversed(parts):
            try:
                ipaddress.ip_address(part)
            except ValueError:
                continue
            if not _is_trusted(part):
                return part
    return peer_host


@api_router.post(
    "/admin/permission-requests/{request_id}/review",
    response_model=PermissionRequest,
    summary="管理端：审批功能权限申请",
)
async def review_admin_permission_request(
    request_id: str,
    body: PermissionRequestReview,
    request: Request,
    _admin: str = Depends(verify_admin),
) -> PermissionRequest:
    """审批权限申请（同意或驳回）；同意时自动将对应工具赋予该用户并在 Gateway 动态生效"""
    store = get_store(request)
    # 强制使用服务端鉴权身份，禁止请求体自报 reviewer 覆盖真实审批人
    body.reviewer = _admin
    try:
        updated = await store.review_permission_request(request_id, body)
    except ValueError as ve:
        raise HTTPException(status_code=409, detail=str(ve))
    if not updated:
        raise HTTPException(status_code=404, detail="Permission request not found")
    dispatch_permission_notify(
        "permission_reviewed",
        updated,
        reviewer_ip=_extract_trusted_client_ip(request),
    )
    return updated


@api_router.get(
    "/admin/grants",
    response_model=AdminGrantListResponse,
    summary="管理端：分页查询已生效的用户工具授权列表",
)
async def list_admin_grants(
    request: Request,
    user_id: Optional[str] = None,
    service_id: Optional[str] = None,
    tool_id: Optional[str] = None,
    keyword: Optional[str] = None,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    _admin: str = Depends(verify_admin),
) -> AdminGrantListResponse:
    """分页查询已生效的 user_grants 列表"""
    store = get_store(request)
    items, total = await store.list_admin_grants(
        user_id=user_id,
        service_id=service_id,
        tool_id=tool_id,
        keyword=keyword,
        limit=limit,
        offset=offset,
    )
    return AdminGrantListResponse(items=items, total=total)


@api_router.post(
    "/admin/grants",
    response_model=List[AdminGrantItem],
    summary="管理端：主动直接为用户授予工具或服务权限",
)
async def create_admin_grant(
    body: AdminGrantCreateRequest,
    request: Request,
    _admin: str = Depends(verify_admin),
) -> List[AdminGrantItem]:
    """管理员主动直接授权（支持传 tool_ids，或传 service_id 授予其下所有非 L0 工具）"""
    store = get_store(request)
    operator = body.granted_by or _admin
    try:
        return await store.admin_direct_grant(
            user_id=body.user_id,
            tool_ids=body.tool_ids,
            service_id=body.service_id,
            granted_by=operator,
            reason=body.reason,
        )
    except ValueError as ve:
        raise HTTPException(status_code=422, detail=str(ve))


@api_router.delete(
    "/admin/grants/{grant_id}",
    summary="管理端：按 grant_id 撤销用户工具授权",
)
async def revoke_admin_grant_by_id(
    grant_id: str,
    request: Request,
    _admin: str = Depends(verify_admin),
) -> Dict[str, Any]:
    """按 grant_id 撤销已生效的工具授权，立即生效并记录操作人"""
    store = get_store(request)
    revoked = await store.revoke_grant_by_id_or_pair(grant_id=grant_id)
    if not revoked:
        raise HTTPException(status_code=404, detail="Grant not found")
    logger.info(
        "Admin grant revoked: operator=%s grant_id=%s user_id=%s tool_id=%s",
        _admin,
        revoked["id"],
        revoked["user_id"],
        revoked["tool_id"],
    )
    return {"revoked": True, **revoked, "revoked_by": _admin}


@api_router.delete(
    "/admin/grants",
    summary="管理端：按 user_id + tool_id 撤销用户工具授权",
)
async def revoke_admin_grant_by_pair(
    request: Request,
    user_id: str = Query(..., min_length=1),
    tool_id: str = Query(..., min_length=1),
    _admin: str = Depends(verify_admin),
) -> Dict[str, Any]:
    """按 user_id 与 tool_id 撤销已生效的工具授权，立即生效并记录操作人"""
    store = get_store(request)
    revoked = await store.revoke_grant_by_id_or_pair(user_id=user_id, tool_id=tool_id)
    if not revoked:
        raise HTTPException(status_code=404, detail="Grant not found")
    logger.info(
        "Admin grant revoked: operator=%s grant_id=%s user_id=%s tool_id=%s",
        _admin,
        revoked["id"],
        revoked["user_id"],
        revoked["tool_id"],
    )
    return {"revoked": True, **revoked, "revoked_by": _admin}


@api_router.get(
    "/admin/users/{user_id}/permissions",
    response_model=UserPermissionsOverview,
    summary="管理端：查询指定员工的完整 MCP 权限视图",
)
async def get_admin_user_permissions(
    user_id: str,
    request: Request,
    _admin: str = Depends(verify_admin),
) -> UserPermissionsOverview:
    """按服务分组聚合返回指定员工所有工具权限状态（auto_l0 / granted / pending / not_granted）与 grant_id"""
    store = get_store(request)
    return await store.get_user_permissions_view(user_id)


from src.api.admin_ext import admin_ext_router  # noqa: E402

api_router.include_router(admin_ext_router)

