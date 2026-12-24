"""通用受控管理扩展透传路由 (admin-ext)

将 /api/v1/services/{service_id}/admin-ext/{subpath} 统一完成 RBAC 鉴权、
模拟员工上下文注入与 SSRF 校验后，透传至受控子服务的 /internal/admin/{subpath}。
hub-core 保持协议中立，不解析任何业务专属 JSON 字段。
"""

from __future__ import annotations

import logging
import os
import re
import time
from typing import Any, Dict, Optional
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from src.governance.transport import _is_trusted_internal_endpoint
from src.governance.user_context import (
    encode_user_context_header,
    resolve_user_context,
)
from src.registry.models import ServiceStatus


def _get_store(request: Request):
    from src.api.router import get_store
    return get_store(request)


async def _dep_audit_or_admin(
    request: Request,
    x_api_key: Optional[str] = Header(None, alias="X-API-Key"),
    x_admin_key: Optional[str] = Header(None, alias="X-Admin-Key"),
    authorization: Optional[str] = Header(None),
) -> str:
    from src.api.router import verify_audit_or_admin
    return await verify_audit_or_admin(request, x_api_key, x_admin_key, authorization)


async def _verify_admin_dep(
    request: Request,
    x_api_key: Optional[str],
    x_admin_key: Optional[str],
    authorization: Optional[str],
) -> str:
    from src.api.router import verify_admin
    return await verify_admin(request, x_api_key, x_admin_key, authorization)

logger = logging.getLogger(__name__)

admin_ext_router = APIRouter(tags=["admin-ext"])

_SUBPATH_RE = re.compile(r"^[A-Za-z0-9_/-]+$")
_READONLY_POST_SUBPATHS = frozenset({"dry-run", "rules/acl/validate"})


def _validate_subpath(subpath: str) -> str:
    raw = (subpath or "").strip()
    if not raw or raw.startswith("/") or ".." in raw or "://" in raw or "\\" in raw:
        raise HTTPException(status_code=400, detail="Invalid admin-ext subpath")
    if not _SUBPATH_RE.fullmatch(raw):
        raise HTTPException(status_code=400, detail="Invalid admin-ext subpath characters")
    return raw.strip("/")


def _read_internal_secret(request: Request) -> str:
    from src.config import settings

    config = getattr(request.app.state, "config", None)
    return (
        os.getenv("HUB_INTERNAL_SERVICE_SECRET")
        or getattr(config, "internal_service_secret", None)
        or getattr(settings, "internal_service_secret", None)
        or ""
    ).strip()


async def _resolve_target_service(service_id: str, request: Request):
    store = _get_store(request)
    svc = await store.get_service(service_id)
    if not svc:
        raise HTTPException(status_code=404, detail=f"Service '{service_id}' not found")
    if svc.status != ServiceStatus.ACTIVE:
        raise HTTPException(
            status_code=403,
            detail=f"Service '{service_id}' is currently {svc.status.value}.",
        )
    if not _is_trusted_internal_endpoint(
        svc.endpoint_url, svc.id, honor_user_question_allowlist=False
    ):
        raise HTTPException(
            status_code=403,
            detail=f"Service '{service_id}' is not a trusted internal endpoint.",
        )
    parsed = urlparse(svc.endpoint_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(status_code=403, detail="Invalid service endpoint URL")
    return svc, f"{parsed.scheme}://{parsed.netloc}"


async def _build_forward_headers(
    request: Request,
    simulate_emp_no: str,
    operator: Optional[str] = None,
) -> tuple[Dict[str, str], Optional[Dict[str, Any]]]:
    headers: Dict[str, str] = {}
    internal_secret = _read_internal_secret(request)
    if internal_secret:
        headers["X-Internal-Secret"] = internal_secret
    if operator is not None:
        headers["X-Admin-Operator"] = str(operator or "admin").strip() or "admin"

    resolved_employee: Optional[Dict[str, Any]] = None
    emp_no = simulate_emp_no.strip()
    if emp_no:
        resolved_employee = await resolve_user_context(emp_no)
        if resolved_employee is not None:
            headers["X-Hub-User-Id"] = emp_no
            headers["X-Hub-User-Context"] = encode_user_context_header(resolved_employee)
    return headers, resolved_employee


def _build_proxy_response(
    downstream: httpx.Response,
    *,
    attach_employee: bool,
    resolved_employee: Optional[Dict[str, Any]],
) -> Response:
    content_type = downstream.headers.get("content-type", "")
    if "application/json" in content_type.lower():
        try:
            body = downstream.json()
            if attach_employee and isinstance(body, dict):
                body = dict(body)
                body["resolved_employee"] = resolved_employee
            return JSONResponse(status_code=downstream.status_code, content=body)
        except Exception:
            pass
    return Response(
        content=downstream.content,
        status_code=downstream.status_code,
        media_type=content_type or "application/octet-stream",
    )


@admin_ext_router.get(
    "/services/{service_id}/admin-ext/{subpath:path}",
    summary="受控管理扩展只读透传",
)
async def proxy_admin_ext_get(
    service_id: str,
    subpath: str,
    request: Request,
    simulate_emp_no: Optional[str] = None,
    _admin: str = Depends(_dep_audit_or_admin),
) -> Response:
    """透传 GET 至受控子服务 /internal/admin/{subpath}（允许 super_admin / operator / auditor）"""
    clean_subpath = _validate_subpath(subpath)
    _svc, base_url = await _resolve_target_service(service_id, request)
    emp_no = (simulate_emp_no or "").strip()
    headers, resolved_employee = await _build_forward_headers(request, emp_no)

    query_params = [
        (k, v) for k, v in request.query_params.multi_items()
        if k != "simulate_emp_no"
    ]
    target_url = f"{base_url}/internal/admin/{clean_subpath}"
    try:
        async with httpx.AsyncClient(timeout=20.0, trust_env=False) as client:
            resp = await client.get(target_url, params=query_params, headers=headers)
    except httpx.RequestError as exc:
        logger.warning("admin-ext GET %s failed: %s", target_url, exc)
        raise HTTPException(status_code=502, detail=f"Downstream admin-ext unreachable: {exc}")

    return _build_proxy_response(
        resp,
        attach_employee=bool(emp_no),
        resolved_employee=resolved_employee,
    )


@admin_ext_router.post(
    "/services/{service_id}/admin-ext/{subpath:path}",
    summary="受控管理扩展 POST 透传",
)
async def proxy_admin_ext_post(
    service_id: str,
    subpath: str,
    request: Request,
    simulate_emp_no: Optional[str] = None,
    x_api_key: Optional[str] = Header(None, alias="X-API-Key"),
    x_admin_key: Optional[str] = Header(None, alias="X-Admin-Key"),
    authorization: Optional[str] = Header(None),
    _admin: str = Depends(_dep_audit_or_admin),
) -> Response:
    """透传 POST 至受控子服务 /internal/admin/{subpath}（只读校验与 dry-run 允许审计角色，其余写路径强制 hub:admin）"""
    clean_subpath = _validate_subpath(subpath)
    is_write_op = clean_subpath not in _READONLY_POST_SUBPATHS
    operator = _admin
    if is_write_op:
        operator = await _verify_admin_dep(request, x_api_key, x_admin_key, authorization)

    _svc, base_url = await _resolve_target_service(service_id, request)

    raw_body = await request.body()
    json_payload: Any = None
    emp_no = (simulate_emp_no or "").strip()
    if raw_body:
        try:
            import json
            json_payload = json.loads(raw_body.decode("utf-8"))
        except Exception:
            json_payload = None
    if not emp_no and isinstance(json_payload, dict):
        body_emp = json_payload.get("simulate_emp_no")
        if isinstance(body_emp, str):
            emp_no = body_emp.strip()

    headers, resolved_employee = await _build_forward_headers(
        request,
        emp_no,
        operator=str(operator or "admin"),
    )
    query_params = [
        (k, v) for k, v in request.query_params.multi_items()
        if k != "simulate_emp_no"
    ]
    target_url = f"{base_url}/internal/admin/{clean_subpath}"
    start_ts = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=20.0, trust_env=False) as client:
            if json_payload is not None:
                resp = await client.post(
                    target_url, params=query_params, json=json_payload, headers=headers
                )
            else:
                if request.headers.get("content-type"):
                    headers["Content-Type"] = request.headers["content-type"]
                resp = await client.post(
                    target_url, params=query_params, content=raw_body, headers=headers
                )
    except httpx.RequestError as exc:
        duration_ms = round((time.perf_counter() - start_ts) * 1000, 2)
        if is_write_op:
            logger.warning(
                "admin-ext write failed operator=%s service_id=%s subpath=%s duration_ms=%s error=%s",
                operator,
                service_id,
                clean_subpath,
                duration_ms,
                exc,
            )
        else:
            logger.warning("admin-ext POST %s failed: %s", target_url, exc)
        raise HTTPException(status_code=502, detail=f"Downstream admin-ext unreachable: {exc}")

    if is_write_op:
        duration_ms = round((time.perf_counter() - start_ts) * 1000, 2)
        logger.info(
            "admin-ext write operator=%s service_id=%s subpath=%s status_code=%s duration_ms=%s",
            operator,
            service_id,
            clean_subpath,
            resp.status_code,
            duration_ms,
        )

    return _build_proxy_response(
        resp,
        attach_employee=(clean_subpath == "dry-run" or bool(emp_no)),
        resolved_employee=resolved_employee,
    )
